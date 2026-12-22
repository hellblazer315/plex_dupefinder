"""CSV and JSON reports: one entry per title, one row per file."""
import csv
import json
import os
from datetime import datetime, timezone

from plan import report_path

FIELDS = ["server", "found_on", "library", "title", "media_type", "outcome", "reason", "action", "recommended_keep",
          "file", "size_gb", "size_bytes", "resolution", "width", "height", "video_codec", "bitrate_mbps",
          "bitrate_kbps", "audio_codec", "audio_channels", "duration_min", "duration_ms", "arr_tracked", "quality",
          "release_group", "group_source", "custom_format_score", "custom_formats", "scoring_name",
          "dupefinder_score", "plex_media_id", "plex_key"]


def _cell(value):
    if isinstance(value, list):
        value = " | ".join(map(str, value))
    # Stop spreadsheets from running a file name or title as a formula.
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        value = "'" + value
    return value


def media_ids(media_id, info):
    """The Plex id of a copy, for mirrored servers one for each: 'one:12 | two:34'."""
    if "label" in info:
        return " | ".join("%s:%s" % on for on in info["on"].items())
    return media_id


class Report:
    def __init__(self, dry_run, libraries, csv_path=None, json_path=None, server=None, servers=()):
        self.paths = {"csv": csv_path, "json": json_path}
        self.server = server
        self.meta = {"server": server, "started": self._now(), "dry_run": dry_run, "libraries": list(libraries)}
        if len(servers) > 1:
            self.meta["mirrored_servers"] = list(servers)
        self.titles = []

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def add(self, library, title, parts, outcome, reason, actions, recommended=None):
        """actions: {media_id: keep | would_delete | deleted | delete_failed | review | skipped}"""
        files = []
        for media_id, info in parts.items():
            rating = info.get("rating") or {}
            files.append({
                "action": actions.get(media_id, outcome),
                "recommended_keep": media_id == recommended,
                "found_on": [name for name in info.get("on", ()) if name],
                "file": report_path(info),
                "size_bytes": info["file_size"],
                "resolution": info["video_resolution"],
                "width": info["video_width"],
                "height": info["video_height"],
                "video_codec": info["video_codec"],
                "bitrate_kbps": info["video_bitrate"],
                "audio_codec": info["audio_codec"],
                "audio_channels": info["main_audio_channels"],
                "duration_ms": info["video_duration"],
                "arr_tracked": info.get("arr_tracked"),
                "quality": rating.get("quality"),
                "release_group": rating.get("group"),
                "group_source": rating.get("group_source"),
                "custom_format_score": rating.get("custom_format_score"),
                "custom_formats": rating.get("custom_formats", []),
                "scoring_name": rating.get("scoring_name"),
                "dupefinder_score": info.get("score"),
                "plex_media_id": media_ids(media_id, info),
                "plex_key": info.get("title_key") or info["show_key"],
            })
        self.titles.append({"library": library, "title": title,
                            "media_type": next(iter(parts.values()))["media_type"],
                            "outcome": outcome, "reason": reason, "files": files})

    def write(self, completed):
        """Write the requested files and return their paths."""
        totals = {}
        for title in self.titles:
            for f in title["files"]:
                total = totals.setdefault(f["action"], {"files": 0, "size_bytes": 0})
                total["files"] += 1
                total["size_bytes"] += f["size_bytes"]
        meta = dict(self.meta, finished=self._now(), completed=completed, titles=len(self.titles), totals=totals)
        written = []
        for kind, path in self.paths.items():
            if not path:
                continue
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            if kind == "json":
                with open(path, "w", encoding="utf-8") as fp:
                    json.dump({"meta": meta, "titles": self.titles}, fp, indent=2, ensure_ascii=False)
            else:
                with open(path, "w", encoding="utf-8-sig", newline="") as fp:
                    writer = csv.DictWriter(fp, FIELDS)
                    writer.writeheader()
                    for title in self.titles:
                        for f in title["files"]:
                            row = dict({"server": self.server}, **{k: v for k, v in title.items() if k != "files"})
                            row.update(f, size_gb="%.2f" % (f["size_bytes"] / 1024 ** 3),
                                       duration_min="%.1f" % (f["duration_ms"] / 60000) if f["duration_ms"] else "",
                                       bitrate_mbps="%.2f" % (f["bitrate_kbps"] / 1000) if f["bitrate_kbps"] else "")
                            writer.writerow({k: _cell(v) for k, v in row.items()})
            written.append(path)
        return written
