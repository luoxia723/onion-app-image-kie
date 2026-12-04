"""Account-wide request pacing for Harness workers on one machine."""
import fcntl
import os
from pathlib import Path
import random
import time
from urllib.parse import urlsplit


# Separate rate budgets: status requests must not delay admission of new work.
# Leave headroom below the published 20 creates/10s and 10 status reads/s.
_RULES = {"/api/v1/jobs/createTask": ("create", .56),
          "/api/v1/jobs/recordInfo": ("query", .135)}


def wait_for_request_slot(url, deadline=None):
    root = os.environ.get("ONION_KIE_PACING_DIR")
    if not root:
        return True
    rule = _RULES.get(urlsplit(url).path)
    if not rule:
        return True
    name, spacing = rule
    with (Path(root) / f"kie-{name}.pace").open("a+b") as state:
        while True:
            fcntl.flock(state, fcntl.LOCK_EX)
            try:
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    return False
                state.seek(0)
                try:
                    previous = float(state.read(64))
                except ValueError:
                    previous = -spacing
                # A timestamp from before an OS reboot may exceed uptime.
                delay = spacing - (now - previous) if 0 <= previous <= now else 0
                if delay <= 0:
                    state.seek(0)
                    state.truncate()
                    state.write(str(now).encode("ascii"))
                    state.flush()
                    return True
            finally:
                fcntl.flock(state, fcntl.LOCK_UN)
            if deadline is not None and now + delay >= deadline:
                return False
            # Sleeping outside the lock prevents queries from spinning or
            # reserving stale future permits after a process is stopped.
            time.sleep(delay + random.uniform(0, .025))
