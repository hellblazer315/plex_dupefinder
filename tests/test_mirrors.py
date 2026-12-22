"""Mirrored servers: one decision for all of them. Runs the real script against small local fake Plex servers."""
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace as NS

import pytest
from conftest import ROOT
from test_servers import META

from mirrors import Listing, combine, inside_library
from servers import server_runs

GB = 10 ** 9
A, B, C = ("a.mkv", 3 * GB), ("b.mkv", 2 * GB), ("c.mkv", GB)  # the largest wins


class FakePlex:
    """films: {title: [(name, size)]}. The disk and the list Plex keeps are separate, as in real life."""

    def __init__(self, root, films, tmdb=77):
        self.root, self.tmdb = root, tmdb
        self.films, self.disk, number = {}, set(), 0
        for key, (title, copies) in enumerate(films.items(), 1):
            self.films[key] = (title, {})
            for name, size in copies:
                number += 1
                self.films[key][1][number + 100 * len(root)] = ("%s/Films/F/%s" % (root, name), size)
                self.disk.add("%s/Films/F/%s" % (root, name))
        self.deleted, self.refuses, self.log = [], False, []
        plex = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                plex.answer(self)

            def do_DELETE(self):
                key, media = map(int, re.findall(r"\d+", self.path))
                file = plex.films[key][1][media][0]
                plex.deleted.append(os.path.basename(file))
                if not plex.refuses:
                    del plex.films[key][1][media]
                    plex.disk.discard(file)
                self.send_response(500 if plex.refuses else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def film(self, key):
        title, copies = self.films[key]
        media = "".join(
            '<Media id="%d" duration="6000000" bitrate="5000" width="1920" height="1080" audioChannels="6" audioCodec="eac3" '
            'videoCodec="h264" videoResolution="1080"><Part id="%d" key="/p" duration="6000000" file="%s" size="%d" '
            'exists="%d" accessible="%d"/></Media>' % (i, i, file, size, file in self.disk, file in self.disk)
            for i, (file, size) in copies.items())
        return ('<Video ratingKey="%d" key="/library/metadata/%d" type="movie" title="%s">%s<Guid id="tmdb://%d"/></Video>'
                % (key, key, title, media, self.tmdb)) if copies else ""

    def answer(self, request):
        path, _, query = request.path.partition("?")
        self.log.append(request.path)
        body = ""
        if path == "/library/sections":
            body = ('<Directory key="1" type="movie" title="Lib" uuid="u" agent="a" scanner="s" language="en">'
                    '<Location id="1" path="%s/Films"/></Directory>' % self.root)
        elif path == "/library/sections/1/all" and "includeMeta=1" in query and "duplicate" not in query:
            body = META
        elif path == "/library/sections/1/all":
            body = "".join(self.film(k) for k, (_, c) in self.films.items() if len(c) > 1 or "duplicate" not in query)
        elif path.startswith("/library/metadata/"):
            body = self.film(int(path.rsplit("/", 1)[1]))
        count = body.count("<Video ")
        data = ('<?xml version="1.0"?><MediaContainer size="%d" totalSize="%d" machineIdentifier="m" version="1.0">%s'
                '</MediaContainer>' % (count, count, body)).encode()
        request.send_response(404 if path.startswith("/library/metadata/") and not body else 200)
        request.send_header("Content-Type", "text/xml;charset=utf-8")
        request.send_header("Content-Length", str(len(data)))
        request.end_headers()
        request.wfile.write(data)


@pytest.fixture
def mirror(tmp_path):
    for file in ROOT.glob("*.py"):
        shutil.copy(file, tmp_path)
    started = []

    def go(one, two, **kwargs):
        started.extend([FakePlex("/data/one", one), FakePlex("/two", two, **kwargs)])
        return Mirror(tmp_path, *started[-2:])
    yield go
    for plex in started:
        plex.server.shutdown()


class Mirror:
    def __init__(self, folder, one, two):
        self.dir, self.one, self.two = folder, one, two

    def run(self, *args, down=(), text="", **runtime):
        cfg = json.loads((ROOT / "config_sample.json").read_text())
        cfg["RUNTIME"].update(DRY_RUN=False, **runtime)
        cfg["PLEX"].update(LIBRARIES=["Lib"], AUTH_TOKEN="x", SERVERS=[
            {"NAME": n, "SERVER_GROUP": "home", "SERVER_URL": "http://127.0.0.1:%d" % (1 if n in down else p.server.server_port)}
            for n, p in (("one", self.one), ("two", self.two))])
        (self.dir / "config.json").write_text(json.dumps(cfg))
        done = subprocess.run([sys.executable, str(self.dir / "plex_dupefinder.py"), "--csv", str(self.dir / "out.csv"), *args],
                              input=text, capture_output=True, encoding="utf-8", timeout=90,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.code, self.output = done.returncode, done.stdout + done.stderr
        return self

    def auto(self, *args, **kwargs):
        return self.run("--auto", *args, **kwargs)

    @property
    def rows(self):
        with open(self.dir / "out.csv", encoding="utf-8-sig", newline="") as fp:
            return list(csv.DictReader(fp))

    @property
    def actions(self):
        return {os.path.basename(r["file"]): r["action"] for r in self.rows}

    def apply(self, marks, *args, **kwargs):
        rows = self.rows
        for row in rows:
            row["action"] = marks[os.path.basename(row["file"])]
        with open(self.dir / "plan.csv", "w", encoding="utf-8", newline="") as fp:
            writer = csv.DictWriter(fp, list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return self.again(*args, **kwargs)

    def again(self, *args, **kwargs):
        return self.run("--apply", str(self.dir / "plan.csv"), *args, **kwargs)

    @property
    def deleted(self):
        return self.one.deleted, self.two.deleted


def test_one_review_and_deleted_everywhere(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    assert both.auto().code == 0, both.output
    assert [(r["server_group"], r["servers"], r["file"], r["action"]) for r in both.rows] == [
        ("home", "one | two", "F/a.mkv", "keep"), ("home", "one | two", "F/b.mkv", "would_delete")]
    assert both.deleted == ([], [])
    both.auto("--delete")
    assert both.deleted == (["b.mkv"], ["b.mkv"]) and both.actions == {"a.mkv": "keep", "b.mkv": "deleted"}
    assert "Deleted: 2 files" in both.output


def test_edited_report(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.auto()
    marks = {"a.mkv": "delete", "b.mkv": "keep"}
    assert both.apply(marks).deleted == ([], []) and both.actions["a.mkv"] == "would_delete"
    assert both.apply(marks, "--delete").deleted == (["a.mkv"], ["a.mkv"])


def test_duplicate_on_one_server_only(mirror):
    """Either server can have one the other does not."""
    for films in (({"Film": [A, B]}, {"Film": [A]}), ({"Film": [A]}, {"Film": [A, B]})):
        both = mirror(*films)
        both.auto("--delete")
        assert sorted(both.deleted) == [[], ["b.mkv"]]
        assert {r["file"]: r["servers"] for r in both.rows}["F/a.mkv"] == "one | two"


@pytest.mark.parametrize("two", [[B], [B, C]])
def test_a_server_never_loses_its_only_good_copy(mirror, two):
    both = mirror({"Film": [A, B]}, {"Film": two})
    both.auto("--delete")
    assert both.deleted == ([], []) and "the copy to keep is not on two" in both.output
    assert set(both.actions.values()) == {"review"}
    marks = dict.fromkeys(both.actions, "delete")
    both.apply(dict(marks, **{"a.mkv": "keep"}), "--delete")
    assert both.deleted == ([], []) and "the copy to keep is not on this server" in both.output


def test_each_server_can_keep_another_copy(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [B, C]})
    both.auto()
    both.apply({"a.mkv": "keep", "b.mkv": "delete", "c.mkv": "keep"}, "--delete")
    assert both.deleted == (["b.mkv"], ["b.mkv"])


@pytest.mark.parametrize("two, reason", [
    ({"Film": [A, ("b.mkv", 2 * GB + 1)]}, "different size"),
    ({"Film": [A], "Other": [B]}, "two lists these copies as different titles"),
])
def test_servers_that_disagree(mirror, two, reason):
    both = mirror({"Film": [A, B]}, two)
    both.auto("--delete")
    assert both.deleted == ([], []) and set(both.actions.values()) == {"review"}
    assert all(reason in r["reason"] for r in both.rows)
    both.apply({"a.mkv": "keep", "b.mkv": "delete"}, "--delete")
    assert both.deleted == ([], []) and reason in both.output


def test_matched_to_different_titles_is_for_a_person(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]}, tmdb=78)
    both.auto("--delete")
    assert both.deleted == ([], []) and "different titles (TMDB 77 vs 78)" in both.output
    both.apply({"a.mkv": "keep", "b.mkv": "delete"}, "--delete")
    assert both.deleted == (["b.mkv"], ["b.mkv"])


def test_kept_file_missing_on_one_server_stops_the_title_everywhere(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.auto()
    both.two.disk.discard("/two/Films/F/a.mkv")
    both.apply({"a.mkv": "keep", "b.mkv": "delete"}, "--delete")
    assert both.deleted == ([], []) and "[two] a file is missing" in both.output
    both.auto("--delete")
    assert both.deleted == ([], []) and "[two] a file is missing" in both.output


def test_one_server_fails_and_the_same_report_finishes_the_job(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.auto()
    both.two.refuses = True
    both.apply({"a.mkv": "keep", "b.mkv": "delete"}, "--delete")
    assert both.actions["b.mkv"] == "delete_failed" and both.rows[0]["reason"].endswith("not deleted on two")
    assert "Deleted: 1 files" in both.output
    both.two.refuses = False
    both.again("--delete")
    assert both.deleted == (["b.mkv"], ["b.mkv", "b.mkv"]) and both.actions["b.mkv"] == "deleted"


def test_file_that_went_missing_on_the_other_server(mirror):
    """Whatever removed it, the entry in Plex goes too."""
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.two.disk.discard("/two/Films/F/b.mkv")
    both.auto("--delete")
    assert both.deleted == (["b.mkv"], ["b.mkv"]) and "[two] Already gone from disk" in both.output


def test_nothing_happens_when_a_server_is_down(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    assert both.auto("--delete", down=["two"]).code == 1 and both.deleted == ([], [])


def test_one_server_of_the_mirror(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.auto("--delete", "--server", "two")
    assert both.deleted == ([], ["b.mkv"])


def test_prompt(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.run("--delete", text="2\n")
    assert both.deleted == (["a.mkv"], ["a.mkv"]) and "one, two" in both.output


def test_skip_list_matches_the_path_on_any_server(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    both.auto()
    cfg = json.loads((both.dir / "config.json").read_text())
    cfg["SKIP_LIST"] = ["/two/"]
    (both.dir / "config.json").write_text(json.dumps(cfg))
    subprocess.run([sys.executable, str(both.dir / "plex_dupefinder.py"), "--auto", "--delete"], timeout=60, capture_output=True)
    assert both.deleted == ([], [])


def test_unavailable_files_are_cleaned_up_per_server(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, ("b.mkv", 0)]})
    both.two.disk.discard("/two/Films/F/b.mkv")
    both.auto("--delete", FIND_UNAVAILABLE=True, SKIP_OTHER_DUPES=True)
    assert both.deleted == ([], ["b.mkv"]) and [r["servers"] for r in both.rows] == ["two"]


def test_full_listing_is_only_read_when_needed(mirror):
    both = mirror({"Film": [A, B]}, {"Film": [A, B]})
    assert "Listing all files" not in both.auto().output
    assert "Listing all files" in mirror({"Film": [A, B]}, {"Film": [A]}).auto().output


# --- matching, without a server ---

def listing(server, key, number, *files):
    item = NS(type="episode" if number else "movie", key=key, parentIndex=1, index=number)
    return Listing(NS(name=server, roots=["/" + server]), item, "TV", "T%s" % key, {
        i: {"file": ["/%s/%s" % (server, f)], "file_size": 5, "tmdb_id": 0, "tvdb_id": 0} for i, f in enumerate(files, 1)})


def shape(titles):
    return [[(p["label"][0], "".join(p["on"])) for p in t.parts.values()] for t in titles]


def test_a_file_with_two_episodes_does_not_join_them():
    scans = {s: [listing(s, "1", 1, "e1", "both"), listing(s, "2", 2, "e2", "both")] for s in "xy"}
    titles = combine(scans, lambda *_: [])
    assert shape(titles) == [[("e1", "xy"), ("both", "xy")], [("e2", "xy"), ("both", "xy")]]
    assert not any(t.problem for t in titles)


def test_a_file_listed_under_another_episode():
    titles = combine({"x": [listing("x", "1", 1, "a", "b")], "y": []}, lambda name, label: [listing("y", "7", 3, "a")])
    assert "another episode" in titles[0].problem


def test_same_path_in_two_library_folders():
    item = listing("x", "1", 0, "a", "b")
    item.server.roots = ["/x/one", "/x/two"]
    item.parts[1]["file"], item.parts[2]["file"] = ["/x/one/F/a"], ["/x/two/F/a"]
    title, = combine({"x": [item], "y": []}, lambda *_: [])
    assert "different library folders" in title.problem and len(title.parts) == 2


@pytest.mark.parametrize("path, roots, expected", [
    ("/storage/Plex/TV/Show/a.mkv", ["/storage/Plex/TV"], "Show/a.mkv"),
    ("/tv/new/Show/a.mkv", ["/tv", "/tv/new/"], "Show/a.mkv"),
    ("D:\\TV\\Show\\a.mkv", ["D:\\TV"], "Show/a.mkv"),
    ("/tvshows/a.mkv", ["/tv"], "/tvshows/a.mkv"),
])
def test_path_inside_the_library(path, roots, expected):
    assert inside_library(path, roots) == expected


def servers(*pairs):
    return {"SERVERS": [{"NAME": n, "SERVER_URL": "u", "SERVER_GROUP": m} for n, m in pairs]}


def test_server_runs():
    mixed = servers(("a", "home"), ("b", ""), ("c", "home"))
    assert server_runs(mixed) == {"home": ["a", "c"], "b": ["b"]}
    assert server_runs(mixed, together=False) == {"a": ["a"], "b": ["b"], "c": ["c"]}


@pytest.mark.parametrize("pairs", [
    [("a", "home")], [("a", "B"), ("b", "B")], [("a", "x/y"), ("b", "x/y")],
    [("a", "h"), ("b", "h"), ("c", "H"), ("d", "H")]])
def test_bad_mirrors(pairs):
    with pytest.raises(ValueError):
        server_runs(servers(*pairs))
