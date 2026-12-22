"""Runs the real script against fake Plex, Sonarr and Radarr servers. No network needed."""
import contextlib
import io
import json
import os
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import pytest
from plexapi.exceptions import NotFound

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GB = 1024 ** 3
SCORES = {"No-RlsGroup": -10000, "LQ": -10000, "WEB Tier 01": 1700}
GROUP_FORMATS = {"NTb": ["WEB Tier 01"], "FLUX": ["WEB Tier 01"], "RARBG": ["LQ"]}
GOOD, PLAIN = "Show S01E01 [WEBDL-1080p]-NTb.mkv", "Show S01E01 [WEBDL-1080p]-EDITH.mkv"


def media(id, name, size=2 * GB, bitrate=5000, width=1920, height=1080, codec="h264",
          channels=6, duration=2400000, exists=True, folder="Season 01"):
    part = NS(id=id * 10, file="/tv/Show/%s/%s" % (folder, name), size=size, exists=exists, audioStreams=lambda: [])
    return NS(id=id, bitrate=bitrate, videoCodec=codec, videoResolution=str(height), height=height,
              width=width, duration=duration, audioCodec="eac3", audioChannels=channels,
              parts=[part], isOptimizedVersion=False)


def episode(*copies, key="/library/metadata/1", number=1, title="Pilot"):
    return NS(type="episode", title=title, index=number, parentIndex=1, grandparentTitle="Show",
              grandparentRatingKey=50, key=key, media=list(copies), reload=lambda timeout: None,
              locations=[c.parts[0].file for c in copies])


def movie(*copies, key="/library/metadata/9", title="Film"):
    return NS(type="movie", title=title, key=key, media=list(copies), guids=[NS(id="tmdb://77")],
              reload=lambda timeout: None)


def formats_for(name):
    stem = name.rsplit(".", 1)[0]
    group = stem.rsplit("-", 1)[1] if "]-" in stem else None
    return group, GROUP_FORMATS.get(group, []) if group else ["No-RlsGroup"]


class Response:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data


class World:
    def __init__(self, folder):
        self.dir = folder
        self.items, self.tracked, self.deleted, self.answers = [], None, [], []
        self.show_ids = ["tvdb://123"]  # what Plex knows about the show
        self.series = {}  # changes to the show in Sonarr
        self.parsed_series = {"id": 5}  # the show a file name belongs to
        self.fail = {}  # Sonarr/Radarr path -> HTTP status
        self.plex_error = None
        self.calls = []  # every change, in order: ("POST", command) or ("DELETE", media id)
        self.library = "/data/Show"  # the title's folder as Sonarr/Radarr sees it
        self.full_checks = 0  # times manual import was asked about a file
        self.parsed_episodes = [{"seasonNumber": 1, "episodeNumber": n} for n in (1, 2)]  # what a file name covers
        self.candidate = {}  # changes to what manual import answers
        self.known = []  # records of files that are not tracked
        self.episode_files = {}  # episode number -> file id, when not the tracked one
        self.obeys = True  # whether an import really switches the tracked file
        self.keep_lock = False
        self.gone = set()  # media ids Plex no longer lists in this run
        self.delete_answer = lambda media_id: 200  # an HTTP status, or an exception to raise
        self.really_deletes = True

    def track(self, copy):
        """Make this the file Sonarr/Radarr knows."""
        self.tracked = copy.parts[0]

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("/api/v3/")[1]
        if path in self.fail:
            return Response(None, self.fail[path])
        if path == "parse":
            group, formats = formats_for(params["title"])
            info = {"releaseGroup": group, "quality": {"quality": {"name": "WEBDL-1080p"}}}
            return Response({"series": self.parsed_series, "movie": {"id": 5}, "parsedEpisodeInfo": info,
                             "parsedMovieInfo": info, "episodes": self.parsed_episodes, "customFormats": [{"name": f} for f in formats]})
        if path == "manualimport":
            self.full_checks += 1
            relative = params["folder"].replace(self.library + "/", "")
            on_disk = [c.parts[0] for i in self.items for c in i.media if c.parts[0].file.endswith("/Show/" + relative)]
            return Response([{"path": params["folder"], "size": p.size, "releaseGroup": None, "indexerFlags": 0,
                              "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1}],
                              "series": {"id": 5}, "movie": {"id": 5}, "episodes": [{"id": 101}, {"id": 102}],
                              "rejections": [{"reason": "Not an upgrade"}], **self.candidate} for p in on_disk[:1]])
        if path.startswith("command/"):
            return Response({"id": 7, "status": "completed"})
        files = []
        if self.tracked:
            name = os.path.basename(self.tracked.file)
            group, formats = formats_for(name)
            files = [{"id": 3, "relativePath": "Season 01/" + name, "size": self.tracked.size, "releaseGroup": group,
                      "customFormats": [{"name": f} for f in formats],
                      "quality": {"quality": {"name": "WEBDL-1080p"}}}]
        return Response({
            "system/status": {},
            "qualityprofile": [{"id": 1, "formatItems": [{"name": n, "score": s} for n, s in SCORES.items()]}],
            "series": [{"id": 5, "path": self.library, "tvdbId": 123, "title": "Show", "qualityProfileId": 1, **self.series}],
            "movie": [{"id": 5, "path": self.library, "tmdbId": 77, "qualityProfileId": 1, "hasFile": bool(files),
                       "movieFileId": 3 if files else 0}],
            "episode": [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "episodeFileId": self.episode_files.get(n, 3)}
                        for n in (1, 2)],
            "episodefile": files + self.known, "moviefile": files + self.known,
        }[path])

    def post(self, url, json=None, headers=None, timeout=None):
        assert url.endswith("/api/v3/command")
        self.calls.append(("POST", json))
        if "command" in self.fail:
            return Response(None, self.fail["command"])
        if json["name"] == "ManualImport" and self.obeys:
            self.episode_files = {n: i for n, i in self.episode_files.items() if i}  # none is without a file now
            name = os.path.basename(json["files"][0]["path"])
            self.tracked = next(c.parts[0] for i in self.items for c in i.media if c.parts[0].file.endswith("/" + name))
        return Response({"id": 7, "status": "queued"}, 201)

    def delete(self, url, headers=None, timeout=None):
        self.calls.append(("DELETE", int(url.rsplit("/", 1)[1])))
        self.deleted.append(int(url.rsplit("/", 1)[1]))
        if self.really_deletes:
            self.gone.add(self.deleted[-1])
        answer = self.delete_answer(self.deleted[-1])
        if isinstance(answer, Exception):
            raise answer
        return Response(None, answer)

    def fetch(self, key):
        """What Plex answers for one item: a series by its number, a title by its key."""
        if isinstance(key, int):
            return NS(guids=[NS(id=i) for i in self.show_ids])
        left = [c for i in self.items if i.key == key for c in i.media if c.id not in self.gone]
        if not left:
            raise NotFound(key)
        return NS(media=left)

    def plex(self, *args, **kwargs):
        if self.plex_error:
            raise self.plex_error
        kind = "show" if any(i.type == "episode" for i in self.items) else "movie"
        section = NS(type=kind, search=lambda **_: list(self.items))
        return NS(library=NS(section=lambda _: section), fetchItem=self.fetch)

    def live(self, **kwargs):
        """A real run. Returns the ids of the deleted copies."""
        self.deleted = []
        self.run("--delete", **kwargs)
        return self.deleted

    def dry(self, *args, **kwargs):
        """A dry run. Returns {media id: action}."""
        self.run("--dry-run", *args, **kwargs)
        return self.actions

    def run(self, *args, arr=True, runtime=None, rules=None, **config):
        self.gone = set()
        cfg = json.loads((ROOT / "config_sample.json").read_text())
        cfg["RUNTIME"].update({"AUTO_DELETE": True, "DRY_RUN": False}, **(runtime or {}))
        cfg["PLEX"].update(LIBRARIES=["Lib"], SERVER_URL="http://plex", AUTH_TOKEN="SECRET")
        for kind in ("SONARR", "RADARR"):
            cfg["SCORING"][kind]["enabled"] = arr
        cfg["SCORING"]["CONFLICTS"].update(rules or {})
        cfg.update(config)
        for name in ("plex_dupefinder.py", "config.py"):
            shutil.copy(ROOT / name, self.dir)
        (self.dir / "config.json").write_text(json.dumps(cfg))
        for name in ("config", "plex_dupefinder"):
            sys.modules.pop(name, None)
        answers = iter(self.answers)

        def answer(_):
            try:
                return next(answers)
            except StopIteration:
                raise EOFError

        script = str(self.dir / "plex_dupefinder.py")
        report = self.dir / "out.json"
        report.unlink(missing_ok=True)
        args = ("--json", str(report)) + args
        if not self.keep_lock:  # an earlier run in this process may still hold it
            (self.dir / "plex_dupefinder.lock").unlink(missing_ok=True)
        output = io.StringIO()
        with mock.patch("plexapi.server.PlexServer", self.plex), \
                mock.patch("requests.get", self.get), mock.patch("requests.delete", self.delete), \
                mock.patch("requests.post", self.post), \
                mock.patch("builtins.input", answer), mock.patch("time.sleep"), \
                mock.patch.object(sys, "argv", [script, *args]), \
                contextlib.redirect_stdout(output), pytest.raises(SystemExit) as stop:
            runpy.run_path(script, run_name="__main__")
        self.code, self.output = stop.value.code, output.getvalue()
        self.report = json.loads(report.read_text()) if report.exists() else None

    @property
    def files(self):
        return [f for t in self.report["titles"] for f in t["files"]]

    @property
    def actions(self):
        return {f["plex_media_id"]: f["action"] for f in self.files}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def pair(world):
    """An episode with a good copy that Sonarr tracks (1) and a worse one (2)."""
    good, plain = media(1, GOOD), media(2, PLAIN)
    world.items = [episode(good, plain)]
    world.track(good)
    return world
