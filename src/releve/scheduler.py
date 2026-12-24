"""The daemon's heartbeat: run a job every interval on one background thread.

The scheduler decides WHEN a pass runs, never WHETHER a call may go out (that
is the quota governor's job). A crashing pass is logged with its traceback and
the loop carries on: a daemon that dies on the first bug would silently stop
collecting data.

A pass that a refusal stopped (a throttle, a spent quota) says when it lifts.
If that comes before the next scheduled pass, one pass runs then: the gateway
throttles for minutes, and its days should not wait for hours. Whatever that
pass meets, the next one is the scheduled one — never two in between, so a
refusal that keeps coming back costs one pass an interval, not a loop.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from releve.clock import Clock, format_paris, utc_now

log = logging.getLogger(__name__)

RESUME_MARGIN = timedelta(minutes=1)
"""How long after a refusal's end the pass it held back runs: the gateway's clock is not ours."""


class Scheduler:
    def __init__(
        self,
        job: Callable[[], datetime | None],
        interval: timedelta,
        *,
        first_delay: timedelta = timedelta(seconds=5),
        clock: Clock = utc_now,
    ) -> None:
        """`job` runs a pass and returns when the earliest refusal it met lifts, if any."""
        self._job = job
        self._interval = interval
        self._first_delay = first_delay
        self._clock = clock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="releve-sync", daemon=True)
        self.started_at: datetime | None = None
        self.last_pass_started: datetime | None = None
        self.last_pass_finished: datetime | None = None
        self.last_pass_crashed = False
        self.next_pass_at: datetime | None = None

    def start(self) -> None:
        self.started_at = self._clock()
        self.next_pass_at = self.started_at + self._first_delay
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._thread.join(timeout)

    def is_healthy(self) -> bool:
        """Alive, the last pass did not crash, and none is overdue or stuck for two intervals."""
        if not self._thread.is_alive() or self.started_at is None or self.last_pass_crashed:
            return False
        reference = self.last_pass_started or self.started_at + self._first_delay
        return self._clock() - reference <= 2 * self._interval + timedelta(minutes=15)

    def _loop(self) -> None:
        scheduled: datetime | None = None  # set while a pass in between comes first
        while not self._stop.wait(self._seconds_to_next_pass()):
            self.last_pass_started = self._clock()
            lifts_at = None
            try:
                lifts_at = self._job()
            except Exception:  # explicitly silenced: the daemon must outlive a bad pass
                log.exception("sync pass crashed")
                self.last_pass_crashed = True
            else:
                self.last_pass_crashed = False
            finished = self._clock()
            self.last_pass_finished = finished
            if scheduled is not None:  # that was the pass in between: back to the schedule
                self.next_pass_at, scheduled = scheduled, None
                continue
            self.next_pass_at = finished + self._interval
            if lifts_at is not None and lifts_at + RESUME_MARGIN < self.next_pass_at:
                scheduled = self.next_pass_at
                self.next_pass_at = max(lifts_at + RESUME_MARGIN, finished)
                log.info(
                    "a refusal lifts at %s: one more pass at %s, then the schedule",
                    format_paris(lifts_at),
                    format_paris(self.next_pass_at),
                )

    def _seconds_to_next_pass(self) -> float:
        when = self.next_pass_at or self._clock()  # start() sets it before the thread runs
        return max((when - self._clock()).total_seconds(), 0.0)
