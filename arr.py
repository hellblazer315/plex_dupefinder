"""Sonarr/Radarr access and in-memory release scoring.

Names are adjusted in memory for scoring; nothing is renamed on disk. Only GET requests are
made, except by import_file and rescan, which need IMPORT_KEPT_FILE and a real run.
"""
import os
import re
import time

import requests

QUALITY_TOKEN = re.compile(r"(\d{3,4}p|web|hdtv|sdtv|blu-?ray|dvd|remux|raw-hd)", re.I)
OLD_STYLE_GROUP = re.compile(
    r"^(?P<base>.*?)[\s-]*\[(?P<quality>[^\[\],]+),\s*(?P<group>[A-Za-z0-9][\w.\-]*)\](?P<ext>\.\w+)$")
EPISODES = re.compile(r"s(\d{1,3})((?:[ ._-]*e\d{1,4})+(?:-\d{1,4}(?!\d|p))?)", re.I)
# Tags that can sit where a release group would
NOT_A_GROUP = re.compile(r"^(proper|repack|remux|multi|\d+|\d+p|[xh]\.?26[45]|hevc|av1|aac|e?ac3|dts|flac|truehd|atmos|hdr\d*)$", re.I)


class ArrError(Exception):
    """Sonarr/Radarr could not give a trustworthy answer."""


def real_group(group, placeholders=()):
    """Return the group, or None when it is empty, a quality tag or a placeholder."""
    group = (group or "").strip()
    if not group or group.lower() in {p.lower() for p in placeholders} or NOT_A_GROUP.match(group):
        return None
    return group


def recover_group(filename, placeholders=()):
    """
    Read the group from old-style names: 'Show S01E01 [WEBDL-1080p, NTb].mkv'.
    Returns (name for scoring, group), or (filename, None) when there is none.
    """
    match = OLD_STYLE_GROUP.match(filename)
    if match and QUALITY_TOKEN.search(match["quality"]) and real_group(match["group"], placeholders):
        name = "%s [%s]-%s%s" % (match["base"], match["quality"], match["group"], match["ext"])
        return name, match["group"]
    return filename, None


def episode_span(path):
    """Episodes named in a file, e.g. S01E01-E03 -> (1, 1, 3)."""
    match = EPISODES.search(os.path.basename(path))
    if not match:
        return None
    numbers = [int(n) for n in re.findall(r"\d+", match[2])]
    return int(match[1]), min(numbers), max(numbers)


def folder_name(path):
    """The last folder of a path, on any system."""
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1]


class ArrClient:
    """Sonarr or Radarr. Any failure raises ArrError, never an empty answer."""

    def __init__(self, kind, url, api_key, rules, timeout=30):
        self.rules = rules  # the CONFLICTS section of config.json
        self.kind = kind  # 'sonarr' or 'radarr'
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._profiles = None
        self._all = None  # every series or movie, only read when the usual id does not find a title
        self._series = {}
        self._episodes = {}
        self._parsed = {}  # file name -> what Sonarr/Radarr reads from it
        self._can_import = set()  # titles for which an import was checked in full

    def get(self, path, **params):
        return self._request(requests.get, path, params=params)

    def _command(self, name, **body):
        return self._request(requests.post, "command", json=dict(body, name=name))

    def _request(self, method, path, **kwargs):
        try:
            response = method("%s/api/v3/%s" % (self.url, path),
                              headers={"X-Api-Key": self.api_key}, timeout=self.timeout, **kwargs)
        except requests.RequestException as e:
            raise ArrError("%s is unreachable (%s)" % (self.kind, type(e).__name__)) from e
        if response.status_code not in (200, 201):
            raise ArrError("%s returned HTTP %d for %s" % (self.kind, response.status_code, path))
        try:
            return response.json()
        except ValueError as e:
            raise ArrError("%s returned invalid JSON for %s" % (self.kind, path)) from e

    def check(self):
        self.get("system/status")

    def format_scores(self, profile_id):
        """Custom format scores of a quality profile: {lower-case name: score}."""
        if self._profiles is None:
            self._profiles = {p["id"]: {f["name"].lower(): f["score"] for f in p.get("formatItems", [])}
                              for p in self.get("qualityprofile")}
        if profile_id not in self._profiles:
            raise ArrError("%s has no quality profile %r" % (self.kind, profile_id))
        return self._profiles[profile_id]

    def lookup(self, part_info):
        """Return (series or movie, tracked file). Either is None when it does not exist."""
        return self._lookup_movie(part_info) if self.kind == "radarr" else self._lookup_episode(part_info)

    def _lookup_movie(self, part_info):
        def by_id(tmdb_id):
            return [m for m in self.get("movie", tmdbId=tmdb_id) if m.get("tmdbId") == tmdb_id] if tmdb_id else []

        movies = by_id(part_info["tmdb_id"]) or by_id((self._search(part_info) or {}).get("tmdbId"))
        if not movies:
            return None, None
        # The file inside /movie always reports a custom format score of 0; /moviefile is correct.
        files = self.get("moviefile", movieId=movies[0]["id"]) if movies[0].get("hasFile") else []
        # Radarr can hold records for several files of one movie. Only movieFileId says which is current.
        current = movies[0].get("movieFileId")
        if current:
            files = [f for f in files if f["id"] == current]
        if len(files) > 1 or (current and not files):
            raise ArrError("radarr does not say which file it tracks")
        return movies[0], files[0] if files else None

    def _lookup_episode(self, part_info):
        tvdb_id = part_info["tvdb_id"]
        season, number = part_info["season_number"], part_info["episode_number"]
        if season is None or number is None:
            return None, None
        key = tvdb_id or (tuple(sorted((part_info.get("ids") or {}).items())), *part_info["file"])
        if key not in self._series:
            matches = [s for s in self.get("series", tvdbId=tvdb_id) if s.get("tvdbId") == tvdb_id] if tvdb_id else []
            self._series[key] = matches[0] if matches else self._search(part_info)
        series = self._series[key]
        if not series:
            return None, None
        if series["id"] not in self._episodes:
            files = {f["id"]: f for f in self.get("episodefile", seriesId=series["id"])}
            self._episodes[series["id"]] = {
                (e["seasonNumber"], e["episodeNumber"]): files.get(e.get("episodeFileId"))
                for e in self.get("episode", seriesId=series["id"])}
        return series, self._episodes[series["id"]].get((season, number))

    def _search(self, part_info):
        """
        Find a title without its usual id: by any other id Plex has, else by the folder Sonarr/Radarr keeps it in.
        Only when exactly one fits and none of its ids contradicts Plex.
        """
        if self._all is None:
            self._all = self.get("series" if self.kind == "sonarr" else "movie")
        ids = part_info.get("ids") or {}
        folders = {f.lower() for path in part_info.get("file", ()) for f in re.split(r"[\\/]", path)[:-1]}

        def known(title):
            return {site: str(title[site + "Id"]) for site in ("tvdb", "tmdb", "imdb") if title.get(site + "Id")}

        possible = [t for t in self._all if all(ids.get(site, value) == value for site, value in known(t).items())]
        same_id = [t for t in possible if any(site in ids for site in known(t))]
        same_folder = [t for t in possible if folder_name(t["path"]).lower() in folders]
        found = same_id or same_folder
        return found[0] if len(found) == 1 else None

    def knows(self, part_info, title):
        """Whether the title found by lookup has this episode, with or without a file."""
        if not title or self.kind == "radarr":
            return bool(title)
        return (part_info["season_number"], part_info["episode_number"]) in self._episodes[title["id"]]

    def why_not_found(self, part_info):
        """What to tell a person when lookup finds no title."""
        what = "movie" if self.kind == "radarr" else "show"
        if self.kind == "sonarr" and None in (part_info["season_number"], part_info["episode_number"]):
            return "Plex gives no season or episode number for these files, so they cannot be looked up in sonarr"
        ids = ", ".join("%s %s" % (site.upper(), value) for site, value in sorted((part_info.get("ids") or {}).items()))
        return ("%s does not have this %s, so it cannot score these copies. Looked for %s, and for a %s in the same folder. "
                "Add it to %s, or check that Plex matched it to the right %s" % (
                    self.kind, what, ids or "its ids, but Plex has none", what, self.kind, what))

    def why_unknown_episode(self, part_info, series):
        """What to tell a person when Sonarr has the show, but not this episode."""
        season, number = part_info["season_number"], part_info["episode_number"]
        seasons = {s for s, _ in self._episodes[series["id"]] if s}
        if season in seasons:
            has = "season %d has no episode %d" % (season, number)
        else:
            has = "there is no season %d%s" % (season, " (the last one is %d)" % max(seasons) if seasons else "")
        text = "Plex lists these files as %s season %d episode %d, but in sonarr %s, so they cannot be scored or imported" % (
            series["title"], season, number, has)
        parsed, matched, _ = self.parse(os.path.basename(part_info["file"][0]))
        episodes = parsed.get("episodes") or []
        if matched.get("id") and episodes and (matched["id"] != series["id"] or (
                episodes[0]["seasonNumber"], episodes[0]["episodeNumber"]) != (season, number)):
            return "%s. Going by the file name, sonarr says it is %s season %d episode %d%s. %s" % (
                text, matched.get("title"), episodes[0]["seasonNumber"], episodes[0]["episodeNumber"],
                ", which already has another file" if episodes[0].get("hasFile") else ", which has no file yet",
                "If so, these are probably leftovers: check that the other file plays, then delete these yourself"
                if episodes[0].get("hasFile") else "If so, move the best copy to the folder of that show")
        return text + ". Refresh the show in sonarr, or check the match in Plex"

    def parse(self, name):
        """What Sonarr/Radarr reads from a file name: (whole answer, series or movie, release info)."""
        if name not in self._parsed:
            self._parsed[name] = self.get("parse", title=name)
        parsed = self._parsed[name]
        if self.kind == "sonarr":
            return parsed, parsed.get("series") or {}, parsed.get("parsedEpisodeInfo") or {}
        return parsed, parsed.get("movie") or {}, parsed.get("parsedMovieInfo") or {}

    def rate(self, filename, title, tracked_file=None):
        """
        Score one file with the title's own custom format scores.

        A missing release group is treated as unknown rather than bad: the
        'no group' penalty is left out and group_known is False.
        """
        scores = self.format_scores(title["qualityProfileId"])
        placeholders = self.rules["PLACEHOLDER_GROUPS"]
        name = os.path.basename(filename)
        formats, group, source, quality = set(), None, "unknown", None

        if tracked_file:
            formats = {f["name"] for f in tracked_file.get("customFormats") or []}
            group = real_group(tracked_file.get("releaseGroup"), placeholders)
            source = "arr" if group else "unknown"
            quality = tracked_file["quality"]["quality"]["name"]

        scoring_name = name
        if not group:
            recovered = None
            if self.rules["RECOVER_BRACKET_GROUPS"]:
                scoring_name, recovered = recover_group(name, placeholders)
            parsed, matched, info = self.parse(scoring_name)
            parsed_group = real_group(info.get("releaseGroup"), placeholders)
            if recovered and (parsed_group or "").lower() != recovered.lower():
                parsed_group = None
            # A name that parses as some other title says nothing about this one.
            if matched.get("id") == title["id"]:
                formats |= {f["name"] for f in parsed.get("customFormats") or []}
                if parsed_group:
                    group, source = parsed_group, "filename"
            # Without a quality tag in the name the parser only guesses.
            if not quality and QUALITY_TOKEN.search(name):
                quality = ((info.get("quality") or {}).get("quality") or {}).get("name")

        unknown = {f.lower() for f in self.rules["UNKNOWN_GROUP_FORMATS"]}
        formats = {f for f in formats if f.lower() not in unknown}
        return {
            "group": group,
            "group_source": source,
            "group_known": group is not None,
            "custom_formats": sorted(formats),
            "custom_format_score": sum(scores.get(f.lower(), 0) for f in formats),
            "quality": quality,
            "scoring_name": scoring_name,
        }

    def expect_import(self, part_info, title, tracked_file):
        """
        A quick import_candidate for dry runs of a whole library, where Sonarr/Radarr would have to open
        every file. The first file of a title is checked in full, which shows that its folder is reachable.
        For the others the file name is enough, unless it leaves any doubt.
        """
        if title["id"] in self._can_import and len(part_info["file"]) == 1:
            self._own_path(part_info["file"][0], title["path"])
            parsed, matched, info = self.parse(os.path.basename(part_info["file"][0]))
            quality = ((info.get("quality") or {}).get("quality") or {}).get("name", "Unknown")
            if matched.get("id") == title["id"] and quality != "Unknown" and self._same_episodes(
                    part_info, parsed, title, tracked_file):
                return
        self.import_candidate(part_info, title, tracked_file)
        self._can_import.add(title["id"])

    def _same_episodes(self, part_info, parsed, title, tracked_file):
        """Whether a file name covers all episodes of the tracked file. Without one, this episode and none that has a file."""
        if self.kind == "radarr":
            return True
        if not tracked_file:
            covered = {(e["seasonNumber"], e["episodeNumber"]) for e in parsed.get("episodes") or []}
            return ((part_info["season_number"], part_info["episode_number"]) in covered
                    and not any(self._episodes[title["id"]].get(number) for number in covered))
        needed = {number for number, file in self._episodes[title["id"]].items() if file and file["id"] == tracked_file["id"]}
        return bool(needed) and needed <= {(e["seasonNumber"], e["episodeNumber"]) for e in parsed.get("episodes") or []}

    def import_candidate(self, part_info, title, tracked_file):
        """
        What Sonarr/Radarr makes of a file that should become the tracked one. Changes nothing.
        Raises ArrError unless the file is in the title's own folder: from anywhere else it would
        be imported as a new download, which moves it and deletes the tracked file.
        """
        if len(part_info["file"]) != 1:
            raise ArrError("%s cannot import a file in several parts" % self.kind)
        path = self._own_path(part_info["file"][0], title["path"])
        found = [f for f in self.get("manualimport", folder=path, filterExistingFiles="false") if f.get("path") == path]
        if len(found) != 1 or found[0].get("size") != part_info["file_size"]:
            raise ArrError("%s does not see the kept file in the folder of this title" % self.kind)
        found = found[0]
        if not found.get("quality"):  # it has a record already, just not as the tracked file
            found = self._known_file(title["id"], path)
        owner = found.get("series" if self.kind == "sonarr" else "movie") or {}
        if owner.get("id") != title["id"]:
            raise ArrError("%s takes the kept file for another title" % self.kind)
        if ((found.get("quality") or {}).get("quality") or {}).get("name", "Unknown") == "Unknown":
            raise ArrError("%s cannot tell the quality of the kept file" % self.kind)
        if self.kind == "sonarr":
            episodes = self.get("episode", seriesId=title["id"])
            covered = {e["id"] for e in found.get("episodes") or []}
            if tracked_file:
                needed = {e["id"] for e in episodes if e.get("episodeFileId") == tracked_file["id"]}
            else:
                needed = {e["id"] for e in episodes if (e["seasonNumber"], e["episodeNumber"]) == (
                    part_info["season_number"], part_info["episode_number"])}
                if any(e.get("episodeFileId") for e in episodes if e["id"] in covered):
                    raise ArrError("the kept file also holds an episode that has another file in sonarr")
            if not needed or not needed <= covered:
                raise ArrError("sonarr does not find all episodes of the tracked file in the kept one" if tracked_file
                               else "sonarr takes the kept file for another episode")
        return found

    def _known_file(self, title_id, path):
        """The same answer from the record Sonarr/Radarr already has of a file."""
        if self.kind == "sonarr":
            records, owner = self.get("episodefile", seriesId=title_id), "series"
        else:
            records, owner = self.get("moviefile", movieId=title_id), "movie"
        record = next((r for r in records if r.get("path") == path), None)
        if not record:
            return {"path": path}
        span = episode_span(path)
        return dict(record, **{owner: {"id": title_id}}, episodes=[
            {"id": e["id"]} for e in self.get("episode", seriesId=title_id)
            if span and e["seasonNumber"] == span[0] and span[1] <= e["episodeNumber"] <= span[2]
        ] if self.kind == "sonarr" else [])

    @staticmethod
    def _own_path(plex_path, title_path):
        """The path as Sonarr/Radarr sees it, which can have another root than in Plex."""
        separator = "\\" if "\\" in title_path and "/" not in title_path else "/"
        title_path = title_path.rstrip(separator)
        folders = re.split(r"[\\/]", plex_path)
        name = folder_name(title_path)
        if folders.count(name) != 1:
            raise ArrError("the kept file is not in the folder %r" % name)
        return separator.join([title_path] + folders[folders.index(name) + 1:])

    def import_file(self, part_info, title, tracked_file, wait=120):
        """Make this the tracked file, and return only once that is confirmed."""
        found = self.import_candidate(part_info, title, tracked_file)
        name = os.path.basename(found["path"])
        file = {k: found[k] for k in ("path", "quality", "languages", "indexerFlags", "releaseType") if k in found}
        group = found.get("releaseGroup")
        if not group and self.rules["RECOVER_BRACKET_GROUPS"]:
            group = recover_group(name, self.rules["PLACEHOLDER_GROUPS"])[1]
        file["releaseGroup"] = group or ""
        if self.kind == "sonarr":
            file.update(seriesId=title["id"], episodeIds=[e["id"] for e in found["episodes"]])
        else:
            file["movieId"] = title["id"]
        command = self._command("ManualImport", importMode="copy", files=[file])
        deadline = time.monotonic() + wait
        while command.get("status") in ("queued", "started") and time.monotonic() < deadline:
            time.sleep(1)
            command = self.get("command/%d" % command["id"])
        self._episodes.pop(title["id"], None)
        tracked = self.lookup(part_info)[1]
        if not tracked or os.path.basename(tracked["relativePath"]) != name or tracked.get("size") != part_info["file_size"]:
            raise ArrError("%s did not switch to the kept file (import %s)" % (self.kind, command.get("status")))

    def rescan(self, title_id):
        """Let Sonarr/Radarr drop files that are gone."""
        if self.kind == "sonarr":
            self._command("RescanSeries", seriesId=title_id)
        else:
            self._command("RescanMovie", movieId=title_id)
