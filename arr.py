"""Read-only Sonarr/Radarr access and in-memory release scoring.

Only GET requests are made. Names are adjusted in memory for scoring; nothing is
renamed on disk or changed in Sonarr/Radarr.
"""
import os
import re

import requests

QUALITY_TOKEN = re.compile(r"(\d{3,4}p|web|hdtv|sdtv|blu-?ray|dvd|remux|raw-hd)", re.I)
OLD_STYLE_GROUP = re.compile(
    r"^(?P<base>.*?)[\s-]*\[(?P<quality>[^\[\],]+),\s*(?P<group>[A-Za-z0-9][\w.\-]*)\](?P<ext>\.\w+)$")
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


class ArrClient:
    """Sonarr or Radarr. Any failure raises ArrError, never an empty answer."""

    def __init__(self, kind, url, api_key, rules, timeout=30):
        self.rules = rules  # the CONFLICTS section of config.json
        self.kind = kind  # 'sonarr' or 'radarr'
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._profiles = None
        self._series = {}
        self._episodes = {}

    def get(self, path, **params):
        try:
            response = requests.get("%s/api/v3/%s" % (self.url, path), params=params,
                                    headers={"X-Api-Key": self.api_key}, timeout=self.timeout)
        except requests.RequestException as e:
            raise ArrError("%s is unreachable (%s)" % (self.kind, type(e).__name__)) from e
        if response.status_code != 200:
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
        if not part_info["tmdb_id"]:
            return None, None
        movies = [m for m in self.get("movie", tmdbId=part_info["tmdb_id"])
                  if m.get("tmdbId") == part_info["tmdb_id"]]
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
        if not tvdb_id or season is None or number is None:
            return None, None
        if tvdb_id not in self._series:
            matches = [s for s in self.get("series", tvdbId=tvdb_id) if s.get("tvdbId") == tvdb_id]
            self._series[tvdb_id] = matches[0] if matches else None
        series = self._series[tvdb_id]
        if not series:
            return None, None
        if series["id"] not in self._episodes:
            files = {f["id"]: f for f in self.get("episodefile", seriesId=series["id"])}
            self._episodes[series["id"]] = {
                (e["seasonNumber"], e["episodeNumber"]): files.get(e.get("episodeFileId"))
                for e in self.get("episode", seriesId=series["id"])}
        return series, self._episodes[series["id"]].get((season, number))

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
            parsed = self.get("parse", title=scoring_name)
            matched = parsed.get("series" if self.kind == "sonarr" else "movie") or {}
            info = parsed.get("parsedEpisodeInfo" if self.kind == "sonarr" else "parsedMovieInfo") or {}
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
