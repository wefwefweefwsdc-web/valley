"""The current time for the mock sitting's clock, in one place so tests can freeze it.

Callers import the module and call `wallclock.now()`, never `from ... import now`, so
a test that swaps `now` on this module reaches every caller. JWTs and row timestamps
keep the real time.
"""

from datetime import UTC, datetime


def now() -> datetime:
    return datetime.now(UTC)
