"""Health supervision for interval-driven background loops."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from scrapeyard.runtime.metrics import RECONCILIATION_PASSES, mark_last_success

# A loop is unhealthy after this many intervals without a success, or once
# more than this many passes in a row have failed.
_GRACE_CYCLES = 2.0
_FAILURE_GRACE_COUNT = 1


class BackgroundLoopMonitor:
    """Track pass outcomes and detect a live loop that has stopped succeeding."""

    def __init__(
        self,
        name: str,
        *,
        interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.name = name
        self._grace_seconds = interval_seconds * _GRACE_CYCLES
        self._clock = clock
        self._started_at = clock()
        self._last_success_at: float | None = None
        self._last_failure_type: str | None = None
        self.consecutive_failures = 0
        self._task: asyncio.Task[None] | None = None

    def bind(self, task: asyncio.Task[None]) -> None:
        self._task = task

    def record_success(self) -> None:
        self._last_success_at = self._clock()
        self.consecutive_failures = 0
        RECONCILIATION_PASSES.labels(self.name, "success").inc()
        mark_last_success(self.name)

    def record_failure(self, exc: BaseException) -> None:
        self._last_failure_type = type(exc).__name__
        self.consecutive_failures += 1
        RECONCILIATION_PASSES.labels(self.name, "failure").inc()

    @property
    def background_ok(self) -> bool:
        task = self._task
        if task is None or task.done():
            return False
        if self.consecutive_failures > _FAILURE_GRACE_COUNT:
            return False
        last_healthy = (
            self._started_at if self._last_success_at is None else self._last_success_at
        )
        return self._clock() - last_healthy <= self._grace_seconds

    @property
    def background_detail(self) -> str | None:
        if self.background_ok:
            return None
        task = self._task
        if task is None:
            return f"{self.name} task missing"
        if task.cancelled():
            return f"{self.name} task stopped"
        if task.done():
            exception = task.exception()
            return (
                f"{self.name} task stopped"
                if exception is None
                else f"{self.name} task failed: {type(exception).__name__}"
            )
        failure = self._last_failure_type or "no successful pass"
        return (
            f"{self.name} is outside its success/failure grace; "
            f"consecutive_failures={self.consecutive_failures} "
            f"last_failure={failure} success_grace_seconds={self._grace_seconds:g}"
        )
