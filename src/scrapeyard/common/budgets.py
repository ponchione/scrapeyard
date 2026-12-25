"""Run-scoped execution and output budget enforcement."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, NoReturn, TypeVar

from scrapeyard.common.async_tools import cancel_task_nowait
from scrapeyard.common.host_verdicts import PublicHostVerdicts
from scrapeyard.common.traffic import HostTraffic

T = TypeVar("T")
NumericLimit = int | float
_DEFAULT_MAX_REQUESTS = 10000
_SETTING_DEFAULTS: tuple[tuple[str, str, NumericLimit, type[int] | type[float]], ...] = (
    ("max_duration_seconds", "run_max_duration_seconds", 900.0, float),
    ("max_requests", "run_max_requests", _DEFAULT_MAX_REQUESTS, int),
    ("max_fetched_bytes", "run_max_fetched_bytes", 104857600, int),
    ("max_extracted_records", "run_max_extracted_records", 100000, int),
    ("max_serialized_result_bytes", "run_max_serialized_result_bytes", 52428800, int),
    ("max_browser_debug_bytes", "run_max_browser_debug_bytes", 26214400, int),
)


def _numeric_setting(settings: Any, name: str, default: NumericLimit) -> NumericLimit:
    value = getattr(settings, name, default)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return default


class BudgetLimitName(str, Enum):
    """Stable names used in structured budget diagnostics."""

    run_duration_seconds = "run_duration_seconds"
    requests = "requests"
    fetched_bytes = "fetched_bytes"
    extracted_records = "extracted_records"
    serialized_result_bytes = "serialized_result_bytes"
    browser_debug_bytes = "browser_debug_bytes"


@dataclass(eq=False)
class BudgetExceeded(Exception):
    """Raised when a hard per-run service limit is exceeded."""

    limit_name: BudgetLimitName
    configured_limit: NumericLimit
    observed_amount: NumericLimit

    def __post_init__(self) -> None:
        super().__init__(
            f"Run budget exceeded: {self.limit_name.value} "
            f"configured={self.configured_limit} observed={self.observed_amount}"
        )


class RunBudget:
    """Concurrency-safe aggregate counters plus one monotonic run deadline."""

    def __init__(
        self,
        *,
        max_duration_seconds: float,
        max_fetched_bytes: int,
        max_extracted_records: int,
        max_serialized_result_bytes: int,
        max_browser_debug_bytes: int,
        max_requests: int = _DEFAULT_MAX_REQUESTS,
        clock: Any = time.monotonic,
    ) -> None:
        self.max_duration_seconds = max_duration_seconds
        self.max_requests = max_requests
        self.max_fetched_bytes = max_fetched_bytes
        self.max_extracted_records = max_extracted_records
        self.max_serialized_result_bytes = max_serialized_result_bytes
        self.max_browser_debug_bytes = max_browser_debug_bytes
        self._clock = clock
        self.started_monotonic = float(clock())
        self.deadline_monotonic = self.started_monotonic + max_duration_seconds
        self._fetched_bytes = 0
        self._requests = 0
        self._extracted_records = 0
        self._browser_debug_bytes = 0
        self._estimated_result_bytes = 0
        self._sync_counter_lock = threading.Lock()
        self._exhausted: BudgetExceeded | None = None
        self.traffic = HostTraffic()
        self.public_hosts = PublicHostVerdicts(clock=clock)

    @classmethod
    def from_settings(cls, settings: Any, *, execution: Any = None, clock: Any = time.monotonic) -> RunBudget:
        """Create a budget from the central service settings object."""
        limits: dict[str, Any] = {
            field: coerce(_numeric_setting(settings, setting_name, default))
            for field, setting_name, default, coerce in _SETTING_DEFAULTS
        }
        budget = cls(**limits, clock=clock)
        for name in ("max_requests", "max_fetched_bytes", "max_extracted_records", "max_serialized_result_bytes"):
            value = getattr(execution, name, None)
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(budget, name, min(getattr(budget, name), value))
        return budget

    @property
    def requests(self) -> int:
        return self._requests

    def _enforce_limit(
        self,
        name: BudgetLimitName,
        limit: NumericLimit,
        observed: NumericLimit,
    ) -> None:
        if observed > limit:
            self._exhausted = BudgetExceeded(name, limit, observed)
            raise self._exhausted

    async def reserve_requests(self, amount: int = 1) -> None:
        """Reserve dispatch capacity before allowing any transport attempt."""
        if amount < 1:
            raise ValueError("Request reservation must be positive")
        self.check_deadline()
        observed = self._requests + amount
        self._enforce_limit(BudgetLimitName.requests, self.max_requests, observed)
        self._requests = observed

    async def settle_requests(self, reserved: int, issued: int) -> None:
        """Release unused native-redirect capacity after browser pages close."""
        if not 0 <= issued <= reserved:
            raise ValueError("Invalid settled request reservation")
        self._requests -= reserved - issued

    def snapshot(self) -> dict[str, Any]:
        """Retain effective limits and counters with the exact run's artifact."""
        return {
            "limits": {field: getattr(self, field) for field, *_ in _SETTING_DEFAULTS},
            "requests": self.requests,
            "fetched_bytes": self.fetched_bytes,
            "extracted_records": self.extracted_records,
            "browser_debug_bytes": self.browser_debug_bytes,
            "elapsed_seconds": self.elapsed_seconds,
            "traffic": self.traffic.snapshot(),
        }

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, float(self._clock()) - self.started_monotonic)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - float(self._clock()))

    @property
    def fetched_bytes(self) -> int:
        return self._fetched_bytes

    @property
    def extracted_records(self) -> int:
        return self._extracted_records

    @property
    def browser_debug_bytes(self) -> int:
        return self._browser_debug_bytes

    @property
    def estimated_result_bytes(self) -> int:
        return self._estimated_result_bytes

    @property
    def remaining_fetched_bytes(self) -> int:
        return max(0, self.max_fetched_bytes - self._fetched_bytes)

    def _duration_error(self) -> BudgetExceeded:
        return BudgetExceeded(
            BudgetLimitName.run_duration_seconds,
            self.max_duration_seconds,
            self.elapsed_seconds,
        )

    def check_deadline(self) -> None:
        """Raise immediately if a hard budget or the monotonic deadline is exhausted."""
        if self._exhausted is not None:
            raise self._exhausted
        if float(self._clock()) >= self.deadline_monotonic:
            self._exhausted = self._duration_error()
            raise self._exhausted

    def exhaust_duration(self) -> NoReturn:
        """Persist and raise the stable duration failure after transport cleanup."""

        if self._exhausted is None:
            self._exhausted = self._duration_error()
        raise self._exhausted

    async def check_fetched_capacity(self, amount: int) -> None:
        """Reject a trustworthy declared body size without reserving it."""

        if amount < 0:
            raise ValueError("Fetched byte amount cannot be negative")
        self.check_deadline()
        self._enforce_limit(
            BudgetLimitName.fetched_bytes,
            self.max_fetched_bytes,
            self._fetched_bytes + amount,
        )

    async def _wait_for(self, awaitable: Awaitable[T], *, owned: bool) -> T:
        try:
            self.check_deadline()
        except BaseException:
            if isinstance(awaitable, asyncio.Future):
                if owned:
                    await self._cancel_owned(awaitable)
                else:
                    cancel_task_nowait(awaitable)
            elif inspect.iscoroutine(awaitable):
                awaitable.close()
            raise

        task = asyncio.ensure_future(awaitable)
        try:
            done, _ = await asyncio.wait((task,), timeout=self.remaining_seconds)
        except BaseException:
            if not task.done():
                if owned:
                    await self._cancel_owned(task)
                else:
                    cancel_task_nowait(task)
            raise
        if task in done:
            return task.result()
        if owned:
            await self._cancel_owned(task)
        else:
            cancel_task_nowait(task)
        if self._exhausted is None:
            self._exhausted = self._duration_error()
        raise self._exhausted

    async def wait_for(self, awaitable: Awaitable[T]) -> T:
        """Await work only for the remaining overall run duration.

        ``asyncio.wait`` is used instead of ``wait_for`` so an inner operation's
        own ``TimeoutError`` is not mistaken for overall deadline exhaustion.
        """
        return await self._wait_for(awaitable, owned=False)

    async def wait_for_owned(self, awaitable: Awaitable[T]) -> T:
        """Enforce the deadline while retaining ownership through cancellation.

        Use this for browser work whose external concurrency permit must not be
        released until the browser coroutine has acknowledged cancellation.
        """
        return await self._wait_for(awaitable, owned=True)

    @staticmethod
    async def _cancel_owned(task: asyncio.Future[Any]) -> None:
        """Wait for cancellation acknowledgement despite repeated caller cancels."""

        task.cancel()
        caller_cancelled = False
        while not task.done():
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                caller_cancelled = True
        if task.done() and not task.cancelled():
            with suppress(Exception):
                task.result()
        if caller_cancelled:
            raise asyncio.CancelledError

    async def sleep(self, delay_seconds: float) -> None:
        """Sleep under the one overall deadline."""
        if delay_seconds <= 0:
            self.check_deadline()
            return
        await self.wait_for(asyncio.sleep(delay_seconds))

    async def consume_fetched_bytes(self, amount: int) -> None:
        """Account decoded basic bodies or rendered browser HTML, not wire bytes."""
        if amount < 0:
            raise ValueError("Fetched byte amount cannot be negative")
        self.check_deadline()
        observed = self._fetched_bytes + amount
        self._enforce_limit(BudgetLimitName.fetched_bytes, self.max_fetched_bytes, observed)
        self._fetched_bytes = observed

    def release_fetched_bytes(self, amount: int) -> None:
        """Give back what a discarded fetch consumed."""
        if not 0 <= amount <= self._fetched_bytes:
            raise ValueError("Invalid fetched byte release")
        self._fetched_bytes -= amount

    def reserve_extracted_records(self, amount: int) -> None:
        """Synchronously reserve records before worker-thread extraction.

        A page is accepted or rejected as one unit. Callers reserve its match
        count before constructing selector dictionaries so concurrent targets
        cannot materialize records beyond the aggregate run ceiling.
        """

        if amount < 0:
            raise ValueError("Extracted record amount cannot be negative")
        with self._sync_counter_lock:
            self.check_deadline()
            observed = self._extracted_records + amount
            self._enforce_limit(
                BudgetLimitName.extracted_records,
                self.max_extracted_records,
                observed,
            )
            self._extracted_records = observed

    def enforce_serialized_result_bytes(self, amount: int) -> None:
        """Reject an exact serialized payload size above the configured ceiling."""
        self.check_deadline()
        self._enforce_limit(
            BudgetLimitName.serialized_result_bytes,
            self.max_serialized_result_bytes,
            amount,
        )

    def reserve_estimated_result_bytes(self, amount: int) -> None:
        """Reserve extracted JSON bytes before retaining another value.

        Extraction is synchronous today, but a regular lock keeps this counter
        safe if extraction later moves to worker threads.  Exact serialization
        remains the final authority for non-extraction metadata and escaping.
        """

        if amount < 0:
            raise ValueError("Estimated result byte amount cannot be negative")
        with self._sync_counter_lock:
            self.check_deadline()
            observed = self._estimated_result_bytes + amount
            self._enforce_limit(
                BudgetLimitName.serialized_result_bytes,
                self.max_serialized_result_bytes,
                observed,
            )
            self._estimated_result_bytes = observed

    async def reserve_browser_debug_bytes(
        self,
        requested: int,
        *,
        allow_partial: bool = False,
    ) -> int:
        """Reserve supplementary debug space without failing the run.

        Returns the granted byte count. Screenshots request all-or-nothing
        reservations; excerpts may request a partial reservation for truncation.
        """
        if requested < 0:
            raise ValueError("Browser debug byte amount cannot be negative")
        self.check_deadline()
        remaining = self.max_browser_debug_bytes - self._browser_debug_bytes
        granted = min(requested, remaining) if allow_partial else (
            requested if requested <= remaining else 0
        )
        self._browser_debug_bytes += granted
        return granted

    async def release_browser_debug_bytes(self, amount: int) -> None:
        """Return a reservation when an artifact could not be written."""
        if amount < 0:
            raise ValueError("Browser debug byte amount cannot be negative")
        self._browser_debug_bytes = max(0, self._browser_debug_bytes - amount)
