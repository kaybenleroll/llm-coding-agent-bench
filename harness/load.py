"""The load of this machine. A busy machine runs programs more slowly, which matters where they are timed: when the
machine factor is measured and when a program is marked."""
import os
import time

LIMIT = 2.0         # a 1-minute load average above this is a busy machine
POLL_S = 5.0        # the kernel updates the average every 5 s


def load_1m():
    """The 1-minute load average, to two places."""
    return round(os.getloadavg()[0], 2)


def settle(wait_s):
    """Wait, for up to wait_s seconds, until the load is not above LIMIT. Returns (load, seconds waited); the load is
    still above LIMIT if the wait was not long enough."""
    load = load_1m()
    if load <= LIMIT:
        return load, 0.0
    began = time.monotonic()
    while load > LIMIT and (left := wait_s - (time.monotonic() - began)) > 0:
        time.sleep(min(POLL_S, left))
        load = load_1m()
    return load, round(time.monotonic() - began, 1)
