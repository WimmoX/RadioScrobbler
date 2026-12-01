"""Budget for Spotify Search calls: a fixed number of calls per rolling 24h.

Spotify doesn't publish the Development Mode quota for Search. We used to
probe it (+25 per run that used up its limit, snap down on a real block, see
LessonsLearned.md RS-010), but on 2026-09-24 a real QUOTA_EXCEEDED came at
~700 calls in 24h. The limit is now fixed at CALL_LIMIT, safely below that,
and never changes by itself. A real block still stops all Search calls until
Spotify's Retry-After has passed.
"""
import time
from datetime import datetime, timedelta

import db

CALL_LIMIT = 675   # measured ceiling ~700/24h (2026-09-24); 650 until 2026-12-01


class QuotaExhausted(Exception):
    """Our own self-imposed limit for this window is used up (not a real Spotify block)."""


class BucketExhausted(QuotaExhausted):
    """The sub-allowance of the current bucket (see SearchBudget.set_bucket) is
    used up — NOT the overall limit, so it never counts as evidence about the
    real ceiling."""


class QuotaBlocked(Exception):
    """Spotify itself returned a 429 we should not retry (QUOTA_EXCEEDED)."""

    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"quota exceeded, retry after {retry_after_seconds}s")


class SpotifyUnavailable(Exception):
    """Spotify could not answer (5xx, timeout, connection error), even after a
    few retries. That is NOT "no match": nothing may be cached about the track
    (same rule as reccobeats.SearchFailed, LessonsLearned.md RS-016)."""


class ApiBudget:
    """Budget for a non-Search endpoint whose quota we don't know yet (RS-020:
    get_track). Finds the ceiling the way RS-010 once did for Search, but
    stops climbing at the first real block:

      - a run that used its whole allowance without a block raises the limit
        by STEP for the next run;
      - a QUOTA_EXCEEDED freezes it at (calls in the window) - MARGIN, for good.

    Counted over WINDOW_HOURS (23, not 24): the daily run starts ~24h after
    the previous one, and a 24h window would make every other run find
    yesterday's calls still counted (LessonsLearned RS-019)."""

    SEED = 300
    STEP = 20
    MARGIN = 20
    WINDOW_HOURS = 23

    def __init__(self, conn, endpoint: str = "get_track"):
        self.conn = conn
        self.endpoint = endpoint
        state = db.get_api_quota(conn, endpoint)
        if state is None:
            db.set_api_quota(conn, endpoint, self.SEED, False)
            state = (self.SEED, False)
        self.limit, self.frozen = state

    def used(self) -> int:
        return db.api_calls_in_last_24h(self.conn, self.endpoint, hours=self.WINDOW_HOURS)

    def allowance(self) -> int:
        return max(0, self.limit - self.used())

    def finish(self, used_all: bool, blocked: bool) -> str:
        """Update the limit after a run; returns a line for the log."""
        if blocked:
            ceiling = self.used()
            self.limit, self.frozen = max(0, ceiling - self.MARGIN), True
            db.set_api_quota(self.conn, self.endpoint, self.limit, True)
            return (f"{self.endpoint}: QUOTA_EXCEEDED after {ceiling} calls in {self.WINDOW_HOURS}h; "
                    f"limit frozen at {self.limit}")
        if used_all and not self.frozen:
            self.limit += self.STEP
            db.set_api_quota(self.conn, self.endpoint, self.limit, False)
            return f"{self.endpoint}: whole allowance used without a block; limit raised to {self.limit}"
        return f"{self.endpoint}: limit {self.limit}/{self.WINDOW_HOURS}h" + (" (frozen)" if self.frozen else "")


class SearchBudget:
    """Use as: budget.check() before each Search call, budget.record_call()
    after a successful one, budget.record_block(seconds) on a real 429, and
    budget.finish() once at the end of a run."""

    def __init__(self, conn):
        self.conn = conn
        _, blocked_until = db.get_quota_state(conn)
        self.limit = CALL_LIMIT
        self.blocked_until = datetime.fromisoformat(blocked_until) if blocked_until else None
        self._hit_real_block = False
        self.bucket: str | None = None
        self.bucket_share: float | None = None
        # How long this run may wait, in total, for yesterday's calls to drop
        # out of the rolling window (0 = never wait). A daily run starts ~24h
        # after the previous one spent its budget, so without waiting it finds
        # the budget still full and Spotify only gets asked every other day
        # (seen 2026-11-28..12-01). Waiting lets each freed slot be reused at
        # once, so the calls stay at the same time of day and never exceed
        # the limit.
        self.max_wait_seconds = 0
        self.waited_seconds = 0.0
        self._sleep = time.sleep

    def set_bucket(self, name: str | None, share: float | None = None) -> None:
        """Tag the following calls with a bucket, optionally capped at `share`
        (0..1) of the overall limit per 24h. A bucket without a share is only
        bound by the overall limit — so what a capped bucket leaves unused
        flows to the next one."""
        self.bucket, self.bucket_share = name, share

    @property
    def blocked(self) -> bool:
        """Spotify itself blocked us during this run."""
        return self._hit_real_block

    def exhausted(self) -> bool:
        """The overall self-imposed limit is used up right now."""
        return db.search_calls_in_last_24h(self.conn) >= self.limit

    def wait_for_room(self) -> bool:
        """True if there is room for a call, after waiting (within what is left
        of max_wait_seconds) for the oldest call to leave the 24h window."""
        while self.exhausted():
            oldest = db.oldest_search_call_in_last_24h(self.conn)
            if oldest is None:
                return False
            wait = (oldest + timedelta(hours=24) - datetime.now()).total_seconds() + 1
            if self.waited_seconds + max(wait, 0) > self.max_wait_seconds:
                return False
            if wait > 0:
                if wait > 30:
                    print(f"  Spotify budget full; waiting {int(wait)}s for yesterday's calls to expire...",
                          flush=True)
                self._sleep(wait)
                self.waited_seconds += wait
        return True

    def check(self) -> None:
        """Raise QuotaBlocked/QuotaExhausted if we shouldn't make a Search call right now."""
        if self.blocked_until and self.blocked_until > datetime.now():
            remaining = int((self.blocked_until - datetime.now()).total_seconds())
            raise QuotaBlocked(remaining)
        if not self.wait_for_room():
            raise QuotaExhausted()
        if self.bucket and self.bucket_share is not None:
            if db.search_calls_in_last_24h(self.conn, self.bucket) >= int(self.bucket_share * self.limit):
                raise BucketExhausted()

    def record_call(self) -> None:
        db.log_search_call(self.conn, self.bucket)

    def record_block(self, retry_after_seconds: int) -> None:
        """Call when Spotify returns a 429 we're treating as a real block."""
        self.blocked_until = datetime.now() + timedelta(seconds=retry_after_seconds)
        db.set_blocked_until(self.conn, self.blocked_until.isoformat())
        self._hit_real_block = True

    def finish(self) -> None:
        """Call once at the end of a run. Nothing to do since the limit is fixed;
        kept so the callers don't need to change if that ever comes back."""
