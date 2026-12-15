"""ASGI middlewares: API key auth and request body size cap."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from scrapeyard.api.auth import (
    LOCAL_DEVELOPMENT_CALLER,
    PUBLIC_CALLER,
    APICredential,
    AuthenticatedCaller,
    parse_api_credentials,
)
from scrapeyard.api.response_utils import error_content
from scrapeyard.common.request_hosts import request_host
from scrapeyard.runtime.metrics import (
    HOST_REFUSALS,
    observe_api_request,
    observe_rate_limit_state,
)

logger = logging.getLogger(__name__)


class MetricsMiddleware:
    """Record bounded HTTP metrics using route templates, never raw paths."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500

        async def measured_send(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, measured_send)
        finally:
            route = scope.get("route")
            route_label = getattr(route, "path", None)
            if not isinstance(route_label, str):
                path = scope.get("path")
                route_label = (
                    path
                    if path in {"/health", "/health/live", "/health/ready", "/metrics"}
                    else "unmatched"
                )
            observe_api_request(
                str(scope.get("method", "OTHER")),
                route_label,
                status_code,
                time.perf_counter() - started,
            )


class _RequestBodyTooLarge(Exception):
    """Internal signal raised when a streaming request exceeds the body cap."""


class APIVersionHeaderMiddleware:
    """Advertise the stable unversioned-path contract on every HTTP response."""

    def __init__(self, app: ASGIApp, version: str = "1") -> None:
        self.app = app
        self.version = version.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def versioned_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-scrapeyard-api-version"
                ]
                headers.append((b"x-scrapeyard-api-version", self.version))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, versioned_send)


class RateLimitMiddleware:
    """In-memory sliding-window HTTP request limiter.

    Requests are counted globally per validated API key when a known key is
    presented, otherwise per immediate client IP address. This intentionally
    does not trust forwarding headers; deployments behind a proxy should make
    the proxy enforce its own edge limits or pass authenticated API keys.
    """

    def __init__(
        self,
        app: ASGIApp,
        requests: int,
        window_seconds: float,
        api_keys: set[str] | None = None,
        credentials: tuple[APICredential, ...] | None = None,
        exempt_paths: Iterable[str] = (),
        clock: Callable[[], float] | None = None,
        max_keys: int = 10000,
    ) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be positive")
        self.app = app
        self.request_limit = requests
        self.window_seconds = window_seconds
        if credentials is not None:
            self.api_keys = {credential.secret for credential in credentials}
            self._api_key_buckets: tuple[tuple[str, str], ...] = tuple(
                (credential.secret, f"identity:{credential.identity}")
                for credential in credentials
            )
        else:
            self.api_keys = set(api_keys or ())
            self._api_key_buckets = tuple(
                (key, f"api:{hashlib.sha256(key.encode('utf-8')).hexdigest()}")
                for key in self.api_keys
            )
        self.exempt_paths = set(exempt_paths)
        self.clock = clock or time.monotonic
        self.max_keys = max_keys
        self._requests_by_key: OrderedDict[str, deque[float]] = OrderedDict()
        self._last_prune_at = float("-inf")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._disabled() or scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        key = self._key_for_scope(scope)
        retry_after = self._record_or_reject_sync(key, self.clock())
        if retry_after is not None:
            await _reject(
                scope,
                send,
                429,
                "Rate limit exceeded",
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )
            return

        await self.app(scope, receive, send)

    def _disabled(self) -> bool:
        return self.request_limit <= 0 or self.window_seconds <= 0

    def _key_for_scope(self, scope: Scope) -> str:
        if self._api_key_buckets:
            try:
                provided = _header_value(scope.get("headers", []), b"x-api-key")
            except ValueError:
                provided = None
            if provided is not None:
                api_key = provided.decode("latin-1")
                matched_bucket: str | None = None
                for configured_key, bucket_key in self._api_key_buckets:
                    try:
                        if secrets.compare_digest(api_key, configured_key):
                            matched_bucket = bucket_key
                    except TypeError:
                        continue
                if matched_bucket is not None:
                    return matched_bucket

        client = scope.get("client")
        host = client[0] if client else "unknown"
        return f"ip:{host}"

    async def _record_or_reject(self, key: str, now: float) -> float | None:
        return self._record_or_reject_sync(key, now)

    def _record_or_reject_sync(self, key: str, now: float) -> float | None:
        cutoff = now - self.window_seconds
        self._prune_expired_keys(cutoff, now)
        requests = self._requests_by_key.get(key)
        if requests is None:
            if len(self._requests_by_key) >= self.max_keys:
                oldest_requests = next(iter(self._requests_by_key.values()))
                if oldest_requests and oldest_requests[-1] > cutoff:
                    observe_rate_limit_state("api", "saturated")
                    return max(0.0, oldest_requests[-1] + self.window_seconds - now)
                self._prune_expired_keys(cutoff, now, force=True)
                if len(self._requests_by_key) >= self.max_keys:
                    observe_rate_limit_state("api", "saturated")
                    oldest_requests = next(iter(self._requests_by_key.values()))
                    return max(0.0, oldest_requests[-1] + self.window_seconds - now)
            requests = deque()
            self._requests_by_key[key] = requests
        while requests and requests[0] <= cutoff:
            requests.popleft()

        if len(requests) >= self.request_limit:
            return max(0.0, requests[0] + self.window_seconds - now)

        requests.append(now)
        self._requests_by_key.move_to_end(key)
        return None

    def _prune_expired_keys(
        self,
        cutoff: float,
        now: float,
        *,
        force: bool = False,
    ) -> None:
        if not force and now < self._last_prune_at + self.window_seconds:
            return
        self._last_prune_at = now
        while self._requests_by_key:
            _, requests = next(iter(self._requests_by_key.items()))
            if not requests or requests[-1] <= cutoff:
                self._requests_by_key.popitem(last=False)
                observe_rate_limit_state("api", "expired")
            else:
                break


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _from_itself(scope: Scope) -> bool:
    """Whether the connection came from inside this container.

    One that arrived on loopback did, whatever the client address says: the
    server trusts X-Forwarded-For from loopback. One from another address is
    from the container when it came from the address it arrived on.
    """

    server, client = scope.get("server"), scope.get("client")
    if not server:
        return False
    try:
        local = ipaddress.ip_address(server[0])
    except ValueError:
        return False
    if isinstance(local, ipaddress.IPv6Address) and local.ipv4_mapped is not None:
        local = local.ipv4_mapped
    if local.is_loopback:
        return True
    try:
        peer = ipaddress.ip_address(client[0]) if client else None
    except ValueError:
        return False
    if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped is not None:
        peer = peer.ipv4_mapped
    return peer == local


class HostHeaderMiddleware:
    """Refuse a request whose Host is not a name this deployment answers to.

    A page can name a host whose address changes to this container's own
    loopback after the URL guard has checked it, and a browser then sends it
    here. The browser still says that name in Host, so the request is refused
    before anything reads it (TD-90). A proxy named that way would carry the
    Host of its target instead, which may be a name this deployment gives
    out; so a request from inside the container must name loopback, as the
    container's own health check and the backup do. An empty list leaves
    every Host accepted.
    """

    _LOG_INTERVAL_SECONDS = 10.0

    def __init__(self, app: ASGIApp, allowed_hosts: frozenset[str]) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts
        self._logged_at: float | None = None
        self._unlogged = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.allowed_hosts or scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        values = _header_values(scope.get("headers", []), b"host")
        host = request_host(values[0]) if len(values) == 1 else None
        if (
            host is not None
            and host in self.allowed_hosts
            and (host in _LOOPBACK_HOSTS or not _from_itself(scope))
        ):
            await self.app(scope, receive, send)
            return
        HOST_REFUSALS.inc()
        self._log_refusal(values)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await _reject(scope, send, 400, "Invalid Host header")

    def _log_refusal(self, values: list[bytes]) -> None:
        # A hostile page can send many; one line in ten seconds says enough.
        now = time.monotonic()
        if self._logged_at is not None and now - self._logged_at < self._LOG_INTERVAL_SECONDS:
            self._unlogged += 1
            return
        logger.warning(
            "Refused a request for a host this deployment does not name host=%r "
            "refused_since_last_line=%d",
            [value[:100].decode("ascii", "backslashreplace") for value in values[:2]],
            self._unlogged,
        )
        self._logged_at = now
        self._unlogged = 0


class RequestSizeLimitMiddleware:
    """Reject requests whose body exceeds *max_bytes*.

    Enforced via Content-Length header when present, and via a receive-wrapper
    byte counter for chunked transfers.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_lengths = _header_values(scope.get("headers", []), b"content-length")
        if len(content_lengths) > 1:
            await _reject(scope, send, 400, "Invalid Content-Length")
            return
        if content_lengths:
            content_length = content_lengths[0]
            try:
                declared = _parse_content_length(content_length)
            except ValueError:
                await _reject(scope, send, 400, "Invalid Content-Length")
                return
            if declared > self.max_bytes:
                await _reject(scope, send, 413, "Request body too large")
                return

        consumed = 0

        async def limited_receive() -> Message:
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > self.max_bytes:
                    raise _RequestBodyTooLarge
            return message

        response_started = False

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _RequestBodyTooLarge:
            if not response_started:
                await _reject(scope, send, 413, "Request body too large")


class APIKeyAuthMiddleware:
    """Require a valid ``X-API-Key`` header on every non-exempt request.

    If *keys* is empty, the middleware is a no-op (useful for local dev) and
    logs a single warning on the first request to make the state obvious.
    """

    def __init__(
        self,
        app: ASGIApp,
        keys: set[str] | None = None,
        credentials: tuple[APICredential, ...] | None = None,
        exempt_paths: Iterable[str] = (),
    ) -> None:
        self.app = app
        self.credentials = (
            parse_api_credentials("", legacy_keys=set(keys or ()))
            if credentials is None
            else tuple(credentials)
        )
        self._credential_callers: tuple[tuple[str, AuthenticatedCaller], ...] = tuple(
            (
                credential.secret,
                AuthenticatedCaller(
                    identity=credential.identity,
                    credential_name=credential.name,
                    scopes=credential.scopes,
                    projects=credential.projects,
                ),
            )
            for credential in self.credentials
        )
        self.exempt_paths = set(exempt_paths)
        self._warned_open = False
        self.failed_auth_attempts = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if not self.credentials:
            if not self._warned_open:
                self._warned_open = True
                logger.warning(
                    "API authentication is disabled (no named or legacy credentials); "
                    "local-development caller has all scopes"
                )
            _set_caller(scope, LOCAL_DEVELOPMENT_CALLER)
            await self._call_with_audit(scope, receive, send, LOCAL_DEVELOPMENT_CALLER)
            return

        if scope.get("path") in self.exempt_paths:
            _set_caller(scope, PUBLIC_CALLER)
            await self._call_with_audit(scope, receive, send, PUBLIC_CALLER)
            return

        try:
            provided = _header_value(scope.get("headers", []), b"x-api-key")
        except ValueError:
            self._record_auth_failure(scope, reason="duplicate_header")
            await _reject(scope, send, 400, "Invalid X-API-Key")
            return
        caller: AuthenticatedCaller | None = None
        if provided is not None:
            api_key = provided.decode("latin-1")
            for secret, candidate in self._credential_callers:
                try:
                    is_match = secrets.compare_digest(api_key, secret)
                except TypeError:
                    is_match = False
                if is_match:
                    caller = candidate
        if caller is None:
            self._record_auth_failure(
                scope,
                reason="missing" if provided is None else "invalid",
            )
            await _reject(scope, send, 401, "Missing or invalid API key")
            return

        _set_caller(scope, caller)
        await self._call_with_audit(scope, receive, send, caller)

    def _record_auth_failure(self, scope: Scope, *, reason: str) -> None:
        self.failed_auth_attempts += 1
        logger.warning(
            "API authentication failed reason=%s method=%s path=%s "
            "failure_count=%s",
            reason,
            scope.get("method", "unknown"),
            scope.get("path", "unknown"),
            self.failed_auth_attempts,
        )

    async def _call_with_audit(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        caller: AuthenticatedCaller,
    ) -> None:
        status_code = 500

        async def audit_send(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, audit_send)
        except _RequestBodyTooLarge:
            status_code = 413
            raise
        finally:
            logger.info(
                "API request caller_id=%s credential_name=%s method=%s path=%s "
                "status_code=%s",
                caller.identity,
                caller.credential_name or "none",
                scope.get("method", "unknown"),
                scope.get("path", "unknown"),
                status_code,
            )


def _set_caller(scope: Scope, caller: AuthenticatedCaller) -> None:
    state = scope.setdefault("state", {})
    state["caller"] = caller
    state["caller_identity"] = caller.identity


def _header_value(headers: Iterable[tuple[bytes, bytes]], name: bytes) -> bytes | None:
    values = _header_values(headers, name)
    if len(values) > 1:
        raise ValueError("duplicate header")
    return values[0] if values else None


def _header_values(headers: Iterable[tuple[bytes, bytes]], name: bytes) -> list[bytes]:
    lowered = name.lower()
    return [value for key, value in headers if key.lower() == lowered]


def _parse_content_length(value: bytes) -> int:
    if not value or not value.isdigit():
        raise ValueError("invalid content-length")
    return int(value)


async def _reject(
    scope: Scope,
    send: Send,
    status_code: int,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> None:
    response = JSONResponse(
        status_code=status_code,
        content=error_content(status_code, message),
        headers=headers,
    )
    await response(scope, _noop_receive, send)


async def _noop_receive() -> Message:
    return {"type": "http.disconnect"}
