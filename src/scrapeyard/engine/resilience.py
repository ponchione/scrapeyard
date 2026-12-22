"""Resilience primitives: retry, validation, and circuit breaker."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar

import httpx

from scrapeyard.common.budgets import RunBudget
from scrapeyard.config.schema import BackoffStrategy, OnEmptyAction, RetryConfig, ValidationConfig
from scrapeyard.engine.url_guard import URLResolutionError
from scrapeyard.queue.cancellation import (
    CancellationCheckpoint,
    cancellation_checkpoint,
)
from scrapeyard.runtime.metrics import RETRIES

T = TypeVar("T")

_TRANSIENT_TRANSPORT_ERRORS = (
    # BrowserTransportTimeout is a TimeoutError.
    TimeoutError,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    httpx.ProxyError,
    httpx.TimeoutException,
)
# Browser errors have no type per cause, and each Playwright build has its own
# class. These name the connection failures that httpx.NetworkError covers.
_BROWSER_CONNECTION_FAILURE = re.compile(
    r"net::ERR_(?:CONNECTION_[A-Z_]+|EMPTY_RESPONSE|NETWORK_CHANGED)\b"
    r"|NS_ERROR_(?:NET_RESET|NET_INTERRUPT|CONNECTION_REFUSED)\b"
)
_INVALID_LOCATION_HEADER_MARKER = "invalid url in location header"


def is_invalid_location_protocol_error(exc: BaseException) -> bool:
    """Return True when httpx rejected an unparseable redirect Location header.

    ``httpx.AsyncClient`` builds ``response.next_request`` even when
    ``follow_redirects=False``, raising ``httpx.RemoteProtocolError`` with
    ``"Invalid URL in location header"`` when a response carries a malformed
    ``Location``. That is a permanent response defect, not a transient failure.
    """
    return (
        isinstance(exc, httpx.RemoteProtocolError)
        and _INVALID_LOCATION_HEADER_MARKER in str(exc).lower()
    )


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, RetryableError):
        return exc.status not in {401, 403, 407}
    if is_invalid_location_protocol_error(exc):
        return False
    return (
        isinstance(exc, (URLResolutionError, *_TRANSIENT_TRANSPORT_ERRORS))
        or _BROWSER_CONNECTION_FAILURE.search(str(exc)) is not None
    )


class RetryableError(Exception):
    """Raised when a retryable HTTP status is encountered.

    *debug* describes the response, so the target reports it once retries end.
    """

    def __init__(
        self,
        status: int,
        message: str = "",
        debug: dict[str, Any] | None = None,
    ) -> None:
        self.status = status
        self.debug = debug
        super().__init__(message or f"HTTP {status}")


class RetryHandler:
    """Wraps an async callable with configurable retry and backoff.

    Parameters
    ----------
    config:
        Retry configuration from the scrape config.
    """

    def __init__(
        self,
        config: RetryConfig,
        budget: RunBudget | None = None,
        cancellation_guard: CancellationCheckpoint | None = None,
    ) -> None:
        self._max_attempts = config.max_attempts
        self._backoff = config.backoff
        self._backoff_max = config.backoff_max
        self._budget = budget
        self._cancellation_guard = cancellation_guard

    def _delay(self, attempt: int) -> float:
        """Calculate delay in seconds for the given attempt (0-indexed)."""
        if self._backoff == BackoffStrategy.fixed:
            delay = 1.0
        elif self._backoff == BackoffStrategy.linear:
            delay = float(attempt + 1)
        else:  # exponential
            delay = float(2**attempt)
        return min(delay, self._backoff_max)

    async def execute(self, fn: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        """Call *fn* with retries on configured HTTP and transport failures."""
        for attempt in range(self._max_attempts):
            await cancellation_checkpoint(
                self._cancellation_guard,
                "before_retry_attempt",
            )
            try:
                result = await fn(*args, **kwargs)
                await cancellation_checkpoint(
                    self._cancellation_guard,
                    "after_retry_attempt",
                )
                return result
            except Exception as exc:
                if not _is_transient(exc):
                    raise
                if attempt == self._max_attempts - 1:
                    RETRIES.labels("scrape", "exhausted").inc()
                    raise
                RETRIES.labels("scrape", "scheduled").inc()
                await cancellation_checkpoint(
                    self._cancellation_guard,
                    "before_retry_backoff",
                )
                delay = self._delay(attempt)
                if self._budget is None:
                    await asyncio.sleep(delay)
                else:
                    await self._budget.sleep(delay)
                await cancellation_checkpoint(
                    self._cancellation_guard,
                    "after_retry_backoff",
                )
        raise RuntimeError("RetryHandler exhausted attempts without catching an exception")


def has_extracted_value(value: Any) -> bool:
    """Return whether an extracted selector value contains any non-blank data."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple | set):
        return any(has_extracted_value(item) for item in value)
    return True


@dataclass(slots=True)
class ValidationResult:
    """Outcome of a result validation check."""

    passed: bool
    action: OnEmptyAction
    message: str = ""


class ResultValidator:
    """Validates scraped data against :class:`ValidationConfig` rules."""

    _HIDDEN_PRICE_VISIBILITIES = frozenset({"map", "cart_only", "call_for_price"})

    def __init__(self, config: ValidationConfig) -> None:
        self._required_fields = config.required_fields
        self._min_results = config.min_results
        self._on_empty = config.on_empty

    def _has_required_field(self, field: str, record: dict[str, Any]) -> bool:
        if has_extracted_value(record.get(field)):
            return True
        if field != "price":
            return False
        return record.get("pricing_visibility") in self._HIDDEN_PRICE_VISIBILITIES

    def validate(
        self,
        data: list[dict[str, Any]],
        *,
        budget: RunBudget | None = None,
    ) -> ValidationResult:
        if budget is not None:
            budget.check_deadline()
        if len(data) < self._min_results:
            return ValidationResult(
                passed=False,
                action=self._on_empty,
                message=f"Expected at least {self._min_results} results, got {len(data)}",
            )

        for field in self._required_fields:
            if budget is not None:
                budget.check_deadline()
            for i, record in enumerate(data):
                if budget is not None and i % 64 == 0:
                    budget.check_deadline()
                if not self._has_required_field(field, record):
                    return ValidationResult(
                        passed=False,
                        action=self._on_empty,
                        message=f"Required field {field!r} is empty in record {i}",
                    )

        return ValidationResult(passed=True, action=self._on_empty)


class CircuitOpenError(Exception):
    """Raised when a circuit breaker is open for a domain."""

    def __init__(self, domain: str, cooldown_remaining: float) -> None:
        self.domain = domain
        self.cooldown_remaining = cooldown_remaining
        super().__init__(f"Circuit open for {domain} ({cooldown_remaining:.0f}s remaining)")


class CircuitState(str, Enum):
    """Explicit lifecycle states for one domain circuit."""

    closed = "closed"
    open = "open"
    half_open = "half_open"


@dataclass(frozen=True, slots=True)
class CircuitProbe:
    """Capability granted to the sole caller admitted while half-open."""

    domain: str
    generation: int


@dataclass(slots=True)
class _DomainCircuit:
    state: CircuitState = CircuitState.closed
    failures: int = 0
    opened_at: float = 0.0
    generation: int = 0
    last_accessed_at: float = 0.0


class CircuitBreaker:
    """Per-domain circuit breaker that trips after consecutive failures.

    Parameters
    ----------
    max_consecutive_failures:
        Number of consecutive failures before tripping.
    cooldown_seconds:
        How long to stay open before allowing a probe request.
    """

    def __init__(
        self,
        max_consecutive_failures: int,
        cooldown_seconds: int,
        *,
        max_domains: int = 10000,
        inactive_ttl_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be positive")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds cannot be negative")
        if max_domains < 1:
            raise ValueError("max_domains must be positive")
        if inactive_ttl_seconds <= 0:
            raise ValueError("inactive_ttl_seconds must be positive")
        self._max_failures = max_consecutive_failures
        self._cooldown = cooldown_seconds
        self._max_domains = max_domains
        self._inactive_ttl = inactive_ttl_seconds
        self._prune_interval = min(60.0, inactive_ttl_seconds)
        self._last_prune_at: float | None = None
        self._clock = clock
        self._circuits: dict[str, _DomainCircuit] = {}
        self._lock = threading.RLock()

    def _get_live_circuit(self, domain: str, now: float) -> _DomainCircuit | None:
        circuit = self._circuits.get(domain)
        if (
            circuit is not None
            and circuit.state is CircuitState.closed
            and now - circuit.last_accessed_at >= self._inactive_ttl
        ):
            self._circuits.pop(domain, None)
            return None
        return circuit

    def _prepare_circuit(self, domain: str) -> tuple[float, _DomainCircuit | None]:
        now = self._clock()
        self._prune_inactive_closed(now)
        return now, self._get_live_circuit(domain, now)

    def _touch_circuit(self, domain: str, circuit: _DomainCircuit, now: float) -> None:
        circuit.last_accessed_at = now
        self._circuits.pop(domain, None)
        self._circuits[domain] = circuit

    def check(self, domain: str) -> CircuitProbe | None:
        """Admit closed work or atomically grant the sole half-open probe."""

        with self._lock:
            now, circuit = self._prepare_circuit(domain)
            if circuit is None:
                return None
            self._touch_circuit(domain, circuit, now)
            if circuit.state is CircuitState.closed:
                return None
            elapsed = now - circuit.opened_at
            if circuit.state is CircuitState.open and elapsed >= self._cooldown:
                circuit.state = CircuitState.half_open
                circuit.generation += 1
                return CircuitProbe(domain, circuit.generation)
            remaining = max(0.0, self._cooldown - elapsed)
            raise CircuitOpenError(domain, remaining)

    def record_success(self, domain: str, probe: CircuitProbe | None = None) -> None:
        """Close a circuit after ordinary success or its authorized probe."""

        with self._lock:
            now, circuit = self._prepare_circuit(domain)
            if circuit is None:
                return
            if circuit.state is CircuitState.closed or self._probe_matches(
                circuit,
                domain,
                probe,
            ):
                self._circuits.pop(domain, None)
                return
            self._touch_circuit(domain, circuit, now)

    def record_failure(self, domain: str, probe: CircuitProbe | None = None) -> None:
        """Count a transient failure or reopen after a failed probe."""

        with self._lock:
            now, circuit = self._prepare_circuit(domain)
            if circuit is None:
                self._make_room_for_closed_state(now)
                if len(self._circuits) >= self._max_domains:
                    # Open and half-open entries are deliberately protected. If
                    # the cache is saturated with them, do not weaken those
                    # admission decisions merely to remember a new first failure.
                    return
                circuit = _DomainCircuit(last_accessed_at=now)
                self._circuits[domain] = circuit
            else:
                self._touch_circuit(domain, circuit, now)
            if circuit.state is CircuitState.half_open:
                if not self._probe_matches(circuit, domain, probe):
                    return
                circuit.state = CircuitState.open
                circuit.failures = self._max_failures
                circuit.opened_at = now
                return
            if circuit.state is CircuitState.open:
                return
            circuit.failures += 1
            if circuit.failures >= self._max_failures:
                circuit.state = CircuitState.open
                circuit.opened_at = now

    def abort_probe(self, domain: str, probe: CircuitProbe | None) -> None:
        """Release a cancelled/local-failure probe without penalizing the domain."""

        with self._lock:
            now, circuit = self._prepare_circuit(domain)
            if circuit is None or not self._probe_matches(circuit, domain, probe):
                return
            circuit.state = CircuitState.open
            self._touch_circuit(domain, circuit, now)
            # Preserve the already-expired cooldown so another caller may probe.
            circuit.opened_at = now - self._cooldown

    def state(self, domain: str) -> CircuitState:
        """Return one domain's current state for diagnostics and tests."""

        with self._lock:
            _now, circuit = self._prepare_circuit(domain)
            return CircuitState.closed if circuit is None else circuit.state

    def _prune_inactive_closed(self, now: float, *, force: bool = False) -> None:
        """Periodically expire abandoned sub-threshold histories without touching open probes."""

        if self._last_prune_at is None:
            self._last_prune_at = now
            if not force:
                return
        elif not force and now - self._last_prune_at < self._prune_interval:
            return
        self._last_prune_at = now
        expired: list[str] = []
        for domain, circuit in self._circuits.items():
            if now - circuit.last_accessed_at < self._inactive_ttl:
                break
            if circuit.state is CircuitState.closed:
                expired.append(domain)
        for domain in expired:
            self._circuits.pop(domain, None)

    def _make_room_for_closed_state(self, now: float) -> None:
        """Evict expired or least-recently-used sub-threshold entries at capacity."""

        if len(self._circuits) < self._max_domains:
            return
        self._prune_inactive_closed(now, force=True)
        if len(self._circuits) < self._max_domains:
            return
        for domain, circuit in self._circuits.items():
            if circuit.state is CircuitState.closed:
                self._circuits.pop(domain, None)
                return

    @staticmethod
    def _probe_matches(
        circuit: _DomainCircuit,
        domain: str,
        probe: CircuitProbe | None,
    ) -> bool:
        return bool(
            circuit.state is CircuitState.half_open
            and probe is not None
            and probe.domain == domain
            and probe.generation == circuit.generation
        )
