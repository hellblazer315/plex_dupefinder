"""Runs the real script as separate processes, one per server, against small local fake Plex servers."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import ROOT

from servers import select_server, server_names

COPY = ('<Media id="%d" duration="2400000" bitrate="%d" width="1920" height="1080" audioChannels="6" audioCodec="eac3" '
        'videoCodec="h264" videoResolution="1080"><Part id="%d" key="/p" duration="2400000" file="%s" size="%d"/></Media>')


META = ('<Meta><Type key="/library/sections/1/all?type=1" type="movie" title="Movies" active="1">'
        '<Filter filter="duplicate" filterType="boolean" key="/d" title="Duplicate" type="filter"/>'
        '<Field key="movie.duplicate" title="Duplicate" type="boolean"/></Type>'
        '<FieldType type="boolean"><Operator key="=" title="is"/></FieldType></Meta>')


def fake_plex(root, together=None):
    """A Plex server with one duplicate movie. 'together' is a barrier each scan must reach."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            body, head = "", 'size="1" machineIdentifier="m" version="1.0"'
            if path == "/library/sections":
                body = '<Directory key="1" type="movie" title="Lib" uuid="u" agent="a" scanner="s" language="en"/>'
            elif path == "/library/sections/1/all" and "includeMeta=1" in self.path and "duplicate" not in self.path:
                body = META
            elif path in ("/library/sections/1/all", "/library/metadata/9"):
                if together and path.endswith("all"):
                    together.wait(timeout=20)
                head += ' totalSize="1"'
                copies = {1: COPY % (1, 5000, 10, root + "/Film/a.mkv", 2000), 2: COPY % (2, 4000, 20, root + "/Film/b.mkv", 1000)}
                gone = {int(p.rsplit("/", 1)[1]) for _, p in server.deleted}
                body = '<Video ratingKey="9" key="/library/metadata/9" type="movie" title="Film">%s</Video>' % (
                    "".join(c for i, c in copies.items() if i not in gone))
            data = ('<?xml version="1.0"?><MediaContainer %s>%s</MediaContainer>' % (head, body)).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_DELETE(self):
            server.deleted.append((time.monotonic(), self.path))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.deleted = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def run(tmp_path):
    for file in ROOT.glob("*.py"):
        shutil.copy(file, tmp_path)
    started = []

    def go(*args, together=None, down=(), dry=True, text=None):
        cfg = json.loads((ROOT / "config_sample.json").read_text())
        cfg["RUNTIME"]["DRY_RUN"] = dry
        cfg["PLEX"].update(LIBRARIES=["Lib"], AUTH_TOKEN="x", SERVERS=[])
        for name in ("one", "two"):
            started.append(fake_plex("/" + name, together))
            port = 1 if name in down else started[-1].server_port
            cfg["PLEX"]["SERVERS"].append({"NAME": name, "SERVER_URL": "http://127.0.0.1:%d" % port})
        (tmp_path / "config.json").write_text(json.dumps(cfg))
        result = subprocess.run([sys.executable, str(tmp_path / "plex_dupefinder.py"), *args], input=text or "",
                                capture_output=True, encoding="utf-8", timeout=60,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        result.dir, result.servers = tmp_path, started[-2:]
        return result

    yield go
    for server in started:
        server.shutdown()


def report(folder, name):
    return json.loads((folder / ("out-%s.json" % name)).read_text())


def test_automatic_dry_runs_go_side_by_side(run, tmp_path):
    # The barrier only opens when both servers are being scanned at the same time
    result = run("--auto", "--json", str(tmp_path / "out.json"), together=threading.Barrier(2))
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("one", "two"):
        found = report(tmp_path, name)
        assert found["meta"]["server"] == name
        assert {f["file"][0]: f["action"] for f in found["titles"][0]["files"]} == {
            "/%s/Film/a.mkv" % name: "keep", "/%s/Film/b.mkv" % name: "would_delete"}
        assert (tmp_path / ("decisions-%s.log" % name)).exists() and "[%s] " % name in result.stdout
    assert not any(s.deleted for s in result.servers)


def test_real_deletions_go_one_server_at_a_time(run):
    result = run("--auto", "--delete", dry=False)
    one, two = result.servers
    assert result.returncode == 0, result.stdout + result.stderr
    assert [p for _, p in one.deleted] == [p for _, p in two.deleted] == ["/library/metadata/9/media/2"]
    assert result.stdout.index("===== one") < result.stdout.index("Successfully deleted") < result.stdout.index("===== two")


def test_a_server_that_is_down_does_not_stop_the_others(run, tmp_path):
    result = run("--auto", "--json", str(tmp_path / "out.json"), down=["one"])
    assert result.returncode == 1 and "one: FAILED" in result.stdout and "two: finished" in result.stdout
    assert report(tmp_path, "two")["titles"] and not (tmp_path / "out-one.json").exists()


def test_one_server(run, tmp_path):
    result = run("--auto", "--server", "two", "--json", str(tmp_path / "out.json"))
    assert result.returncode == 0 and "/two/Film" in (tmp_path / "out.json").read_text(encoding="utf-8")
    assert run("--server", "three").returncode == 1


def test_only_one_run_at_a_time(run, tmp_path):
    fcntl = pytest.importorskip("fcntl")
    with open(tmp_path / "plex_dupefinder.lock", "w") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        assert run("--auto").returncode == 3


@pytest.mark.parametrize("names", [["a", "A"], ["../a"], [""]])
def test_bad_names(names):
    with pytest.raises(ValueError):
        server_names({"SERVERS": [{"NAME": n, "SERVER_URL": "u"} for n in names]})


def test_server_settings_fall_back_to_the_shared_ones():
    plex = {"SERVER_URL": "", "AUTH_TOKEN": "t", "LIBRARIES": ["A"],
            "SERVERS": [{"NAME": "a", "SERVER_URL": "u", "LIBRARIES": ["B"]}]}
    select_server(plex, "a")
    assert (plex["SERVER_URL"], plex["AUTH_TOKEN"], plex["LIBRARIES"]) == ("u", "t", ["B"])


def test_edited_report_for_two_servers(run, tmp_path):
    """Both reports in one file. Each server only gets its own rows."""
    run("--auto", "--csv", str(tmp_path / "out.csv"))
    one, two = ((tmp_path / ("out-%s.csv" % n)).read_text(encoding="utf-8-sig") for n in ("one", "two"))
    plan = tmp_path / "plan.csv"
    plan.write_text(one + two.split("\n", 1)[1].replace("would_delete", "review"), encoding="utf-8-sig")
    result = run("--apply", str(plan), "--delete", dry=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [[p for _, p in s.deleted] for s in result.servers] == [["/library/metadata/9/media/2"], []]
