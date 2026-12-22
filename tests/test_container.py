import sys
from datetime import datetime
from unittest import mock

import pytest

import scheduler


def test_second_run_is_refused(pair):
    fcntl = pytest.importorskip("fcntl")
    pair.keep_lock = True
    with open(pair.dir / "plex_dupefinder.lock", "w") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        assert pair.live() == [] and pair.code == 3


def test_runs_without_fcntl(pair):
    """Windows has no fcntl module."""
    with mock.patch.dict(sys.modules, {"fcntl": None}):
        assert pair.live() == [2]


def test_next_run():
    assert scheduler.next_run("0 4 * * 1", datetime(2026, 12, 21, 23, 0)) == datetime(2026, 12, 28, 4, 0)


def test_scheduled_runs_cannot_delete():
    assert "--dry-run" in scheduler.COMMAND and "--delete" not in scheduler.COMMAND


def test_bad_schedule_is_rejected(monkeypatch):
    monkeypatch.setenv("SCHEDULE", "every day")
    with pytest.raises(SystemExit) as stop:
        scheduler.main()
    assert "not a valid cron" in stop.value.code
