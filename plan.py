"""
Read an edited CSV/JSON report and work out what may be deleted because of it.
Nothing is scored here: the file decides, and Plex must still agree with it.
"""
import csv
import json
import os

from conflicts import episode_span

ACTIONS = {"keep": "keep", "delete": "delete", "would_delete": "suggested"}
LEFT_ALONE = ("", "review", "skipped", "deleted", "delete_failed")
COLUMNS = ("library", "title", "action", "file", "size_bytes", "plex_key")


class PlanError(Exception):
    """The file cannot be used. Raised before anything is deleted."""


def copy_key(files):
    """A copy is identified by its path; the parts of a split file are joined as in the CSV."""
    return " | ".join(files)


def report_path(info):
    """The path of a copy in reports: inside the library for mirrored servers, otherwise in full."""
    return info.get("label") or info["file"]


def _text(value):
    """Undo the quote the CSV report puts before values that look like a formula."""
    value = str(value or "")
    return value[1:] if value[:1] == "'" and value[1:2] in ("=", "+", "-", "@") else value


def _server_group(row):
    """Older reports call it server."""
    return row.get("server_group", row.get("server"))


def _read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fp:
        first = fp.readline()
        fp.seek(0)
        # Excel saves with semicolons in some countries
        reader = csv.DictReader(fp, delimiter=";" if first.count(";") > first.count(",") else ",")
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise PlanError("missing columns: %s" % ", ".join(missing))
        for row in reader:
            if any(value for value in row.values()):
                yield "line %d" % reader.line_num, dict(
                    {k: _text(row.get(k)) for k in COLUMNS}, server_group=_text(_server_group(row)))


def _read_json(path):
    with open(path, encoding="utf-8-sig") as fp:
        data = json.load(fp)
    try:
        for title in data["titles"]:
            for f in title["files"]:
                yield "%s" % title["title"], {
                    "server_group": _server_group(data["meta"]) or "", "library": title["library"],
                    "title": title["title"], "action": f["action"], "file": copy_key(f["file"]),
                    "size_bytes": f["size_bytes"], "plex_key": f["plex_key"]}
    except (KeyError, TypeError, AttributeError) as e:
        raise PlanError("not a Plex Dupefinder report (%s)" % e) from e


def read_plan(path):
    """Return the rows of a report. Raises PlanError listing what is wrong with it."""
    read = _read_json if path.lower().endswith(".json") else _read_csv
    rows, errors, seen = [], [], {}
    try:
        for where, row in read(path):
            action = str(row["action"] or "").strip().lower()
            if action not in ACTIONS and action not in LEFT_ALONE:
                errors.append("%s: unknown action %r" % (where, row["action"]))
                continue
            row["mark"] = ACTIONS.get(action)
            row["group"] = (row["server_group"], row["library"], row["title"], row["plex_key"])
            if row["mark"]:
                try:
                    row["size"] = int(row["size_bytes"])
                except (TypeError, ValueError):
                    errors.append("%s: size_bytes is %r, not a whole number" % (where, row["size_bytes"]))
                if not row["file"]:
                    errors.append("%s: no file" % where)
            identity = row["group"] + (row["file"],)
            if identity in seen:
                errors.append("%s: same title and file as %s" % (where, seen[identity]))
            seen[identity] = where
            rows.append(row)
    except UnicodeDecodeError as e:
        raise PlanError("not saved as UTF-8. In Excel, choose 'CSV UTF-8' when saving") from e
    except (OSError, ValueError, csv.Error) as e:
        raise PlanError(str(e)) from e
    if errors:
        more = ["... and %d more" % (len(errors) - 10)] if len(errors) > 10 else []
        raise PlanError("\n  ".join(["%d problem(s)" % len(errors)] + errors[:10] + more))
    return rows


def plan_servers(rows, configured, chosen):
    """The servers to run the file on, in config order. [] means the one server of a normal config."""
    named = {r["server_group"] for r in rows if r["mark"]}
    if not configured:
        if len(named) > 1:
            raise PlanError("it covers several servers, but PLEX > SERVERS in config.json is empty")
        return []
    unknown = sorted(n for n in named if n and n not in configured)
    if unknown:
        raise PlanError("server or server group not in config.json: %s. Make a new report if you changed SERVERS" % ", ".join(unknown))
    if "" in named:
        raise PlanError("the server_group column is empty on some rows")
    return [n for n in configured if n in named and (not chosen or n in chosen)]


class Plan:
    """The rows for one server."""

    def __init__(self, rows, server=None, only_edited=False):
        self.wanted = ("delete",) if only_edited else ("delete", "suggested")
        self.rows = {}
        for row in rows:
            if server is None or row["server_group"] == server:
                self.rows.setdefault(row["file"], []).append(row)

    def state(self, copy):
        """'keep', 'delete', 'conflict' or None (leave it alone) for one path."""
        marks = {r["mark"] for r in self.rows.get(copy, [])}
        # A file with several episodes has a row for each of them, and only one file to delete
        if marks.intersection(self.wanted):
            return "delete" if marks <= {"delete", "suggested"} else "conflict"
        return "keep" if "keep" in marks else None

    def _same_size(self, copy, size):
        return all(r["size"] == size for r in self.rows[copy] if r["mark"])

    def _groups(self, copies):
        return {r["group"] for c in copies for r in self.rows[c]}

    def deletions(self):
        """{path: title} of everything the file wants deleted."""
        return {copy: rows[0]["title"] for copy, rows in self.rows.items() if self.state(copy) in ("delete", "conflict")}

    def title(self, parts):
        """
        Compare one title in Plex with the file.
        Returns {'keep': [ids], 'delete': [ids], 'problem': str or None}.
        """
        copies = {i: copy_key(report_path(p)) for i, p in parts.items()}
        states = {i: self.state(c) for i, c in copies.items()}
        kept = [i for i, s in states.items() if s == "keep"]
        keep = [i for i in kept if self._same_size(copies[i], parts[i]["file_size"])]
        delete = [i for i, s in states.items() if s in ("delete", "conflict")]
        return {"keep": keep, "delete": delete,
                "problem": self._problem(parts, copies, states, kept, keep, delete) if delete else None}

    def _problem(self, parts, copies, states, kept, keep, delete):
        if "conflict" in states.values():
            return "a file with several episodes is not marked delete on all of its rows"
        if not all(self._same_size(copies[i], parts[i]["file_size"]) for i in delete):
            return "the size of a file marked delete has changed"
        if not keep:
            return "the size of the file marked keep has changed" if kept else "no copy is marked keep"
        if not any(self._groups([copies[k]]) & self._groups([copies[d]]) for k in keep for d in delete):
            return "Plex listed these copies as different titles when the report was made"
        left = {(os.path.basename(f).lower(), parts[i]["file_size"]) for i in parts if i not in delete for f in parts[i]["file"]}
        if any((os.path.basename(f).lower(), parts[i]["file_size"]) in left for i in delete for f in parts[i]["file"]):
            return "same name and size as a kept copy: may be one file reached by two paths"
        return None


def episode_id(info, number=None):
    return info["series_key"], info["season_number"], info["episode_number"] if number is None else number


def related_titles(key, titles, delete, keep):
    """
    Keys of all titles that need a kept copy before these files may go: this one, and the
    other episodes in the same files, unless a copy kept here holds them too.
    None when such an episode has no other copy.
    """
    parts = titles[key]
    needed = {key}
    paths = {copy_key(parts[i]["file"]) for i in delete}
    needed.update(k for k, other in titles.items() if paths & {copy_key(p["file"]) for p in other.values()})
    by_episode = {episode_id(next(iter(p.values()))): k for k, p in titles.items()}
    kept = [episode_span(parts[i]["file"][0]) for i in keep]
    for i in delete:
        span = episode_span(parts[i]["file"][0]) if parts[i]["media_type"] == "episode" else None
        for number in range(span[1], span[2] + 1) if span and span[1] != span[2] else ():
            if any(k and k[0] == span[0] and k[1] <= number <= k[2] for k in kept):
                continue
            other = by_episode.get(episode_id(parts[i], number))
            if other is None:
                return None
            needed.add(other)
    return needed
