"""Proxy URL validation, resolution, and redaction utilities."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from scrapeyard.engine.url_guard import (
    _parse_url_syntax,
    assert_public_url,
    redact_userinfo_in_url,
)

if TYPE_CHECKING:
    from scrapeyard.config.schema import ProxyConfig, TargetConfig

_DIRECT_PROXY = "direct"
# This common subset is accepted by the httpx basic transport and by both
# browser transports.  In particular, httpx rejects SOCKS4/4a while browser
# engines do not consistently accept the remote-DNS ``socks5h`` spelling.
ALLOWED_PROXY_SCHEMES: tuple[str, ...] = ("http", "https", "socks5")
_ALLOWED_PROXY_SCHEMES_TEXT = ", ".join(sorted((*ALLOWED_PROXY_SCHEMES, _DIRECT_PROXY)))
# Rotating proxy gateways choose a sticky exit IP from a session token in the
# credentials. Each run replaces this placeholder with one fresh token.
PROXY_SESSION_PLACEHOLDER = "{session}"


def new_proxy_session_token() -> str:
    """Return a random token that is safe inside proxy credentials."""
    return secrets.token_hex(8)


def apply_proxy_session(proxy_url: str | None, token: str) -> str | None:
    """Substitute the run's session token into a proxy URL placeholder."""
    if proxy_url is None or PROXY_SESSION_PLACEHOLDER not in proxy_url:
        return proxy_url
    return proxy_url.replace(PROXY_SESSION_PLACEHOLDER, token)


def _validate_session_placeholder(proxy_url: str, netloc: str) -> None:
    if "{" not in proxy_url and "}" not in proxy_url:
        return
    remainder = proxy_url.replace(PROXY_SESSION_PLACEHOLDER, "")
    if "{" in remainder or "}" in remainder:
        raise ValueError("Proxy URL braces are only allowed in the {session} placeholder")
    userinfo = netloc.rpartition("@")[0] if "@" in netloc else ""
    if userinfo.count(PROXY_SESSION_PLACEHOLDER) != proxy_url.count(PROXY_SESSION_PLACEHOLDER):
        raise ValueError("The {session} placeholder is only supported in proxy credentials")


def normalize_proxy_url(value: str) -> str:
    """Return a trimmed proxy URL or raise ValueError for malformed input."""
    proxy_url = value.strip()
    if proxy_url == _DIRECT_PROXY:
        return proxy_url
    parsed, _host, _port = _parse_url_syntax(
        proxy_url,
        ALLOWED_PROXY_SCHEMES,
        label="Proxy URL",
        scheme_error=f"Proxy URL scheme must be one of: {_ALLOWED_PROXY_SCHEMES_TEXT}",
        missing_host_error="Proxy URL must include a hostname",
    )
    _validate_session_placeholder(proxy_url, parsed.netloc)
    return proxy_url


def _normalize_checked_proxy_url(
    value: str,
    *,
    resolve_dns: bool,
    allow_unresolved: bool = True,
) -> str:
    proxy_url = normalize_proxy_url(value)
    if proxy_url != _DIRECT_PROXY:
        assert_public_url(
            proxy_url,
            allowed_schemes=ALLOWED_PROXY_SCHEMES,
            resolve_dns=resolve_dns,
            allow_unresolved=allow_unresolved,
        )
    return proxy_url


def normalize_public_proxy_url(value: str) -> str:
    """Normalize a user-supplied proxy URL and reject non-public destinations."""
    return _normalize_checked_proxy_url(value, resolve_dns=False)


def normalize_service_proxy_url(value: str) -> str:
    """Validate an operator default against the same resolved runtime guard."""

    return _normalize_checked_proxy_url(value, resolve_dns=True, allow_unresolved=False)


def resolve_proxy(
    target: TargetConfig,
    job_proxy: ProxyConfig | None,
    service_proxy_url: str,
) -> str | None:
    """Resolve the effective proxy URL for a target.

    Precedence: target.proxy > job_proxy > service_proxy_url.
    Returns None if no proxy is configured or if the resolved value is "direct".
    """
    if target.proxy is not None:
        candidate = target.proxy.url
    elif job_proxy is not None:
        candidate = job_proxy.url
    else:
        candidate = service_proxy_url.strip()
    if not candidate or candidate == _DIRECT_PROXY:
        return None
    return candidate


def redact_proxy_url(url: str) -> str:
    """Return 'host:port' from a proxy URL, stripping scheme and credentials."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        host = None
    if not host:
        redacted = redact_userinfo_in_url(url)
        if "@" in redacted:
            redacted = redacted.rsplit("@", 1)[1]
        return redacted or "<redacted>"
    try:
        port = parsed.port
    except ValueError:
        return host
    if port is not None:
        formatted_host = f"[{host}]" if ":" in host else host
        return f"{formatted_host}:{port}"
    return host
