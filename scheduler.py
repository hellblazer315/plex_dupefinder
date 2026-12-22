#!/usr/bin/env python3
"""
Keeps the container up. Without SCHEDULE it only waits, and you run the tool
with 'docker exec'. With SCHEDULE (a cron expression such as "0 4 * * 1") it
also writes reports at those times. Scheduled runs never delete anything.
"""
import os
import signal
import subprocess
import sys
import time
from datetime import datetime

from croniter import croniter
from pytz import timezone

# --dry-run always wins over --delete and config.json
COMMAND = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "plex_dupefinder.py"),
           "--dry-run", "--auto", "--csv", "--json"]


def next_run(schedule, now):
    return croniter(schedule, now).get_next(datetime)


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    schedule = os.environ.get("SCHEDULE", "").strip()
    if not schedule:
        print("Ready. No SCHEDULE set, so nothing runs until you use: "
              "docker exec plex_dupefinder plex_dupefinder --auto --csv --json", flush=True)
        while True:
            signal.pause()
    if not croniter.is_valid(schedule):
        sys.exit("SCHEDULE is not a valid cron expression: %r" % schedule)

    tz = timezone(os.environ.get("TZ") or "UTC")
    while True:
        due = next_run(schedule, datetime.now(tz))
        print("Next report run: %s" % due.isoformat(), flush=True)
        while (left := (due - datetime.now(tz)).total_seconds()) > 0:
            time.sleep(min(left, 60))  # short sleeps notice clock changes
        result = subprocess.run(COMMAND, stdin=subprocess.DEVNULL)
        print("Report run finished with exit code %d" % result.returncode, flush=True)


if __name__ == "__main__":
    main()
