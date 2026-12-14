"""Proxy URL validation, resolution, and redaction utilities."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from scrapeyard.engine.url_guard import assert_public_url, redact_userinfo_in_url

if TYPE_CHECKING:
    from scrapeyard.config.schema import ProxyConfig, TargetConfig

_DIRECT_PROXY = "direct"
# This common subset is accepted by the httpx basic transport and by both
# browser transports.  In particular, httpx rejects SOCKS4/4a while browser
# engines do not consistently accept the remote-DNS ``socks5h`` spelling.
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5"})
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


def _validate_session_placeholder(proxy_url: str) -> None:
    if "{" not in proxy_url and "}" not in proxy_url:
        return
    remainder = proxy_url.replace(PROXY_SESSION_PLACEHOLDER, "")
    if "{" in remainder or "}" in remainder:
        raise ValueError("Proxy URL braces are only allowed in the {session} placeholder")
    netloc = urlparse(proxy_url).netloc
    userinfo = netloc.rpartition("@")[0] if "@" in netloc else ""
    if userinfo.count(PROXY_SESSION_PLACEHOLDER) != proxy_url.count(PROXY_SESSION_PLACEHOLDER):
        raise ValueError("The {session} placeholder is only supported in proxy credentials")


def normalize_proxy_url(value: str) -> str:
    """Return a trimmed proxy URL or raise ValueError for malformed input."""
    proxy_url = value.strip()
    if proxy_url == _DIRECT_PROXY:
        return proxy_url
    if "\\" in proxy_url:
        raise ValueError("Proxy URL must not contain backslashes")
    if any(char.isspace() for char in proxy_url):
        raise ValueError("Proxy URL must not contain whitespace")
    if any(ord(char) < 32 or ord(char) == 127 for char in proxy_url):
        raise ValueError("Proxy URL must not contain control characters")
    _validate_session_placeholder(proxy_url)

    parsed = urlparse(proxy_url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        allowed = ", ".join(sorted(_ALLOWED_PROXY_SCHEMES | {_DIRECT_PROXY}))
        raise ValueError(f"Proxy URL scheme must be one of: {allowed}")
    if not parsed.hostname:
        raise ValueError("Proxy URL must include a hostname")
    if "%" in parsed.hostname:
        raise ValueError("Proxy URL hostname must not contain percent escapes")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Proxy URL port is invalid") from exc
    return proxy_url


def normalize_public_proxy_url(value: str) -> str:
    """Normalize a user-supplied proxy URL and reject non-public destinations."""
    proxy_url = normalize_proxy_url(value)
    if proxy_url != _DIRECT_PROXY:
        assert_public_url(
            proxy_url,
            allowed_schemes=tuple(_ALLOWED_PROXY_SCHEMES),
            resolve_dns=False,
        )
    return proxy_url


def normalize_service_proxy_url(value: str) -> str:
    """Validate an operator default against the same resolved runtime guard."""

    proxy_url = normalize_proxy_url(value)
    if proxy_url != _DIRECT_PROXY:
        assert_public_url(
            proxy_url,
            allowed_schemes=tuple(_ALLOWED_PROXY_SCHEMES),
            allow_unresolved=False,
        )
    return proxy_url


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
        return None if target.proxy.url == _DIRECT_PROXY else target.proxy.url

    if job_proxy is not None:
        return None if job_proxy.url == _DIRECT_PROXY else job_proxy.url

    stripped = service_proxy_url.strip()
    if not stripped or stripped == _DIRECT_PROXY:
        return None
    return stripped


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
