"""Account-wide request pacing for Harness workers on one machine."""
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
    from local_app.instance import InstanceLock
    from local_app.config import UserError
    name, spacing = rule
    path = Path(root) / f"kie-{name}.pace"
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        try:
            lock = InstanceLock(path.with_suffix('.guard'))
        except UserError:
            time.sleep(.015)
            continue
        try:
            with path.open('a+b') as state:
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
            lock.close()
        if deadline is not None and now + delay >= deadline:
            return False
        # Sleep without reserving a future permit or blocking other workers.
        time.sleep(delay + random.uniform(0, .025))
