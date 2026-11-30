#!/usr/bin/env python3
"""Nightly scheduler: fetch new data + run the research loop at schedule.nightly_research_utc."""
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from engine import load_config, registry

cfg = load_config()
hh, mm = map(int, cfg["schedule"]["nightly_research_utc"].split(":"))

while True:
    now = datetime.now(timezone.utc)
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    print(f"next research run {nxt:%Y-%m-%d %H:%M} UTC", flush=True)
    time.sleep((nxt - now).total_seconds())
    registry.event("info", "scheduler", "nightly research starting")
    rc = subprocess.call([sys.executable, "cli.py", "nightly"])
    registry.event("info" if rc == 0 else "error", "scheduler", f"nightly research finished (exit {rc})")
