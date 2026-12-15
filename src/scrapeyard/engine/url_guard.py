"""URL safety checks to prevent SSRF on scrape targets and webhook destinations."""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import (
    ParseResult,
    SplitResult,
    quote,
    quote_plus,
    unquote_plus,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)

import idna
import yaml
from yaml import YAMLError

from scrapeyard.common.yaml import ScrapeyardSafeLoader
from scrapeyard.engine.ip_policy import ip_is_blocked


class UnsafeURLError(ValueError):
    """Raised when a URL points at a non-public address."""


class URLResolutionError(OSError):
    """Raised when DNS cannot currently provide a usable destination."""


@dataclass(frozen=True, slots=True)
class ResolvedPublicURL:
    """A URL whose network connection is pinned to one validated public IP."""

    connect_url: str
    host_header: str
    sni_hostname: str


_DISALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "broadcasthost",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
        "localhost",
        "localhost.localdomain",
        "localhost6",
        "localhost6.localdomain6",
    }
)

# URLs embedded in free-form text that we scrub before returning stored config
# YAML, logs, or result metadata to clients. A URL starts at the first letter
# of a run of scheme characters that ends in "://". The lookbehind tries only
# the start of each run (group 1 skips its leading non-letters), so a long run
# with no "://" costs linear time instead of a backtrack from every position.
_URL_IN_TEXT_RE = re.compile(
    r"(?<![a-z0-9+.-])([0-9+.-]*)([a-z][a-z0-9+.-]*://[^\s\"']+)", re.IGNORECASE
)
_UNSAFE_URL_CHARS_RE = re.compile(r"[\\\s\x00-\x1f\x7f]")
_URL_AUTHORITY_RE = re.compile(r"^([a-z][a-z0-9+.-]*://)([^/?#]*)(.*)$", re.IGNORECASE)
_QUERY_SEPARATOR_RE = re.compile(r"([&;])")
_DEFAULT_SCHEME_PORTS = frozenset({("http", 80), ("https", 443)})

_REDACTED_VALUE = "<redacted>"
_ACTIVE_DEPLOYMENT_SECRETS: ContextVar[tuple[str, ...]] = ContextVar(
    "scrapeyard_active_deployment_secrets",
    default=(),
)
_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "accesskey",
        "authorization",
        "apikey",
        "awsaccesskeyid",
        "cookie",
        "key",
        "proxyauthorization",
        "sig",
        "signature",
        "setcookie",
        "xapikey",
        "xamzsignature",
        "xgoogsignature",
    }
)
_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "signature",
    "session",
)
_SECRET_CONTAINER_KEYS = frozenset({"headers", "extraheaders"})


def _hostname_is_blocked(host: str) -> bool:
    name = host.lower().rstrip(".")
    # Browsers answer every name under .localhost with loopback themselves
    # (RFC 6761), without asking DNS, so no lookup here would see it.
    return name in _DISALLOWED_HOSTS or name.endswith(".localhost")


# httpx percent-encodes these in an ASCII host, so the name it requests is not
# the one written. No DNS name contains them.
_CLIENT_ESCAPED_HOST_CHARS = frozenset("<>^")


# No DNS name is longer. IDNA encodes a label before it checks the label's
# length, and Python's punycode is quadratic, so a page's next link with a
# host of 16,000 distinct non-ASCII characters held a run thread for 16 s.
_MAX_HOSTNAME_CHARS = 253


def _idna2003_hostname(host: str) -> str:
    """Return the ASCII form Python's resolver gives *host* (IDNA 2003)."""
    if len(host.rstrip(".")) > _MAX_HOSTNAME_CHARS:
        raise UnsafeURLError(f"URL hostname is longer than {_MAX_HOSTNAME_CHARS} characters")
    try:
        return host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise UnsafeURLError("URL hostname is invalid") from exc


def _require_one_reading(host: str, canonical: str) -> None:
    """Refuse *host* unless the HTTP client requests the name *canonical*.

    Python resolves with IDNA 2003, which rewrites characters IDNA 2008 keeps:
    ``straße.test`` is ``strasse.test`` here but ``xn--strae-oqa.test`` to
    httpx and to browsers. The guard would then vouch for one site while the
    client requested another. A non-ASCII host is accepted only when strict
    IDNA 2008, which is what httpx applies, encodes it to the same name. That
    also refuses names httpx rejects but a browser maps to something else
    (``my_site.straße.test``). The ASCII ``xn--`` spelling of a refused name
    means one site to every reader.
    """
    if host.isascii():
        if _CLIENT_ESCAPED_HOST_CHARS.intersection(host):
            raise UnsafeURLError("URL hostname contains a character HTTP clients escape")
        return
    try:
        requested = idna.encode(host.lower()).decode("ascii").lower().rstrip(".")
    except UnicodeError:  # idna.IDNAError is one.
        requested = None
    if requested != canonical:
        raise UnsafeURLError(
            "URL hostname is read differently by IDNA 2003 and IDNA 2008; "
            "use its ASCII (xn--) form"
        )


def canonical_hostname(host: str) -> str:
    """Return the one ASCII name every reader derives from *host*, or refuse it."""
    canonical = _idna2003_hostname(host)
    _require_one_reading(host, canonical)
    return canonical



def canonical_url_origin(url: str) -> tuple[str, str, int] | None:
    """Return a browser-compatible canonical origin identity for *url*.

    Unicode and ASCII IDNA spellings share an identity, as do equivalent IP
    spellings and implicit or explicit default ports. Invalid URLs have no
    origin identity and fail closed at callers that scope credentials.
    """

    try:
        parsed = urlparse(url)
        raw_host = parsed.hostname
        parsed_port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if not scheme or not raw_host:
        return None
    literal = _folded_ip(raw_host.rstrip("."))
    if literal is None:
        try:
            host = canonical_hostname(raw_host)
        except UnsafeURLError:
            return None
        if not raw_host.isascii():
            literal = _folded_ip(host)
    if literal is not None:
        host = str(literal)
    port = (
        parsed_port
        if parsed_port is not None
        else 443 if scheme == "https" else 80 if scheme == "http" else -1
    )
    return scheme, host, port


_OCTAL_DIGITS = frozenset("01234567")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _ipv4_number(part: str) -> int | None:
    """WHATWG URL's IPv4 number parser: decimal, ``0`` octal or ``0x`` hex."""
    if not part:
        return None
    if len(part) >= 2 and part[0] == "0":
        if part[1] in ("x", "X"):
            part, radix, digits = part[2:], 16, _HEX_DIGITS
        else:
            part, radix, digits = part[1:], 8, _OCTAL_DIGITS
        if not part:
            return 0  # "0x" and "0" read as zero.
        if any(char not in digits for char in part):
            return None
        return int(part, radix)
    if not (part.isascii() and part.isdigit()):
        return None
    return int(part)


def _host_parts(host: str) -> list[str]:
    parts = host.split(".")
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    return parts


def _ends_in_a_number(host: str) -> bool:
    """Whether a browser must read *host* as IPv4 (WHATWG "ends in a number")."""
    last = _host_parts(host)[-1]
    if last and last.isascii() and last.isdigit():
        return True
    return _ipv4_number(last) is not None


def _legacy_ipv4_address(host: str) -> ipaddress.IPv4Address | None:
    """Parse *host* as an IPv4 address the way a browser does (WHATWG URL).

    Covers the forms ``ipaddress`` refuses: fewer than four parts, octal and
    hex parts, ``0x`` alone. ``inet_aton`` read those differently: it refused
    an empty hex part, so ``0x7f.0x.0x.1`` passed as a name a browser
    requests as 127.0.0.1.
    """
    if not host:
        return None
    parts = _host_parts(host)
    if len(parts) > 4:
        return None
    last_value = _ipv4_number(parts[-1])
    if last_value is None or last_value >= 256 ** (5 - len(parts)):
        return None
    address = last_value
    for index in range(len(parts) - 1):
        value = _ipv4_number(parts[index])
        if value is None or value > 255:
            return None
        address += value << (8 * (3 - index))
    return ipaddress.IPv4Address(address)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return _legacy_ipv4_address(host)


def _folded_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The one address every spelling of an IP host names, or None for a name."""
    literal = _parse_ip_literal(host)
    if isinstance(literal, ipaddress.IPv6Address) and literal.ipv4_mapped is not None:
        return literal.ipv4_mapped
    return literal


def _parse_url_syntax(
    url: str,
    allowed_schemes: tuple[str, ...],
    *,
    label: str = "URL",
    scheme_error: str | None = None,
    missing_host_error: str | None = None,
) -> tuple[ParseResult, str, int | None]:
    """Validate URL lexical syntax, scheme, hostname, and port."""
    if _UNSAFE_URL_CHARS_RE.search(url) is not None:
        if "\\" in url:
            raise UnsafeURLError(f"{label} must not contain backslashes")
        if any(char.isspace() for char in url):
            raise UnsafeURLError(f"{label} must not contain whitespace")
        raise UnsafeURLError(f"{label} must not contain control characters")

    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise UnsafeURLError(f"{label} is malformed") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        raise UnsafeURLError(scheme_error or f"{label} scheme {scheme!r} is not allowed")

    host = parsed.hostname
    if not host or not host.strip("."):
        raise UnsafeURLError(missing_host_error or f"{label} has no hostname")
    if "%" in host:
        raise UnsafeURLError(f"{label} hostname must not contain percent escapes")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURLError(f"{label} port is invalid") from exc
    return parsed, host, port


def _parse_public_url(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
) -> tuple[ParseResult, int | None, str | None, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    parsed, host, port = _parse_url_syntax(url, allowed_schemes)

    ip_host = host.rstrip(".")
    literal = _parse_ip_literal(ip_host)
    if literal is not None:
        if ip_is_blocked(literal):
            raise UnsafeURLError(f"URL points at non-public IP {literal}")
        return parsed, port, None, literal

    canonical = _idna2003_hostname(host)
    if _hostname_is_blocked(canonical):
        raise UnsafeURLError(f"Hostname {canonical!r} is blocked")

    if not host.isascii():
        literal = _parse_ip_literal(canonical)
        if literal is not None and ip_is_blocked(literal):
            raise UnsafeURLError(f"URL points at non-public IP {literal}")
    if literal is None and _ends_in_a_number(canonical):
        # A browser refuses such a host, or reads it as an address this
        # parser does not; either way it is no DNS name.
        raise UnsafeURLError("URL hostname ends in a number but is not an IPv4 address")

    # Last, so a Unicode spelling of a blocked name or of a private address is
    # still reported as what it is. A public address spelled in Unicode
    # (８.８.８.８) is refused too: httpx cannot request it, and every key
    # derived from the URL refuses it.
    _require_one_reading(host, canonical)
    if literal is not None:
        return parsed, port, None, literal
    return parsed, port, canonical, None


def _resolve_public_addresses(
    host: str,
    port: int | None,
    *,
    allow_unresolved: bool,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve *host* via DNS and ensure every resolved address is public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError as exc:
        raise UnsafeURLError("URL hostname is invalid") from exc
    except socket.gaierror as exc:
        if not allow_unresolved:
            raise URLResolutionError(f"Hostname {host!r} could not be resolved") from exc
        return []

    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for *_head, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if ip_str in seen:
            continue
        seen.add(ip_str)
        try:
            address = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip_is_blocked(address):
            raise UnsafeURLError(
                f"Hostname {host!r} resolves to non-public address {address}"
            )
        addresses.append(address)
    return addresses


def public_dns_hostname(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
) -> str | None:
    """Run the lexical checks and return the hostname DNS has yet to confirm.

    Rejects a banned scheme, a banned hostname or a literal non-public IP, as
    :func:`assert_public_url` does. Returns ``None`` when the host is an IP
    literal: the checks have then judged the destination itself, and DNS has
    nothing to add. Otherwise returns the canonical name that function
    resolves, which is also the key of a run's cached verdicts.
    """

    _parsed, _port, dns_host, _literal = _parse_public_url(url, allowed_schemes=allowed_schemes)
    return dns_host


def assert_public_url(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
    resolve_dns: bool = True,
    allow_unresolved: bool = True,
) -> None:
    """Reject URLs that point at non-public destinations.

    The check has two layers:

    1. Lexical — reject banned scheme, banned hostnames, or literal private IPs.
    2. DNS — when *resolve_dns* is true and the hostname resolves, ensure every
       resolved address is public. Resolution failures are allowed by default
       because direct fetches against non-resolving hosts fail anyway. Callers
       using proxies or remote browsers should set *allow_unresolved* to false
       because DNS may be resolved outside this process.
    """

    host = public_dns_hostname(url, allowed_schemes=allowed_schemes)
    if host is None or not resolve_dns:
        return
    _resolve_public_addresses(host, None, allow_unresolved=allow_unresolved)


def resolve_public_url(url: str) -> ResolvedPublicURL:
    """Resolve once and return connection parameters pinned to a public IP.

    The original hostname is retained for HTTP Host and TLS SNI, while the
    socket destination uses the address validated here. This closes the DNS
    rebinding window for direct HTTP clients.
    """
    parsed, port, dns_host, literal = _parse_public_url(url)

    if literal is None:
        assert dns_host is not None
        addresses = _resolve_public_addresses(dns_host, port, allow_unresolved=False)
        if not addresses:
            raise URLResolutionError(f"Hostname {dns_host!r} resolved to no usable address")
        literal = addresses[0]
        sni_hostname = dns_host
        host_authority = f"[{dns_host}]" if ":" in dns_host else dns_host
    else:
        sni_hostname = str(literal)
        host_authority = (
            f"[{literal}]" if isinstance(literal, ipaddress.IPv6Address) else str(literal)
        )

    ip_authority = f"[{literal}]" if isinstance(literal, ipaddress.IPv6Address) else str(literal)
    if port is not None:
        ip_authority = f"{ip_authority}:{port}"
        host_authority = f"{host_authority}:{port}"
    userinfo = ""
    if "@" in parsed.netloc:
        userinfo = f"{parsed.netloc.rsplit('@', 1)[0]}@"
    connect_url = urlunparse(parsed._replace(netloc=f"{userinfo}{ip_authority}"))
    return ResolvedPublicURL(connect_url, host_authority, sni_hostname)


def activate_deployment_secret_redaction(
    secret_values: tuple[str, ...],
) -> Token[tuple[str, ...]]:
    """Activate resolved-secret redaction for the current run context."""

    return _ACTIVE_DEPLOYMENT_SECRETS.set(tuple(value for value in secret_values if value))


def reset_deployment_secret_redaction(token: Token[tuple[str, ...]]) -> None:
    """Restore the prior run-scoped secret redaction context."""

    _ACTIVE_DEPLOYMENT_SECRETS.reset(token)


def active_deployment_secrets() -> tuple[str, ...]:
    """Return the resolved secrets of the run in this context."""

    return _ACTIVE_DEPLOYMENT_SECRETS.get()


def redact_deployment_secrets(text: str, secret_values: Any = None) -> str:
    """Replace raw and URL-encoded forms of resolved deployment secrets."""

    return redact_deployment_secrets_with_count(text, secret_values)[0]


def _secret_variants(secret_values: Any) -> tuple[str, ...]:
    values = (
        _ACTIVE_DEPLOYMENT_SECRETS.get()
        if secret_values is None
        else tuple(value for value in secret_values if isinstance(value, str) and value)
    )
    return _variants_longest_first(values)


# Redaction runs once per string of every record, so each run's few secrets
# are expanded and sorted once instead of per string. Equal-length variants are
# ordered by value, not by set order, which follows the per-process hash seed:
# overlapping ones would otherwise redact differently from process to process.
@lru_cache(maxsize=32)
def _variants_longest_first(values: tuple[str, ...]) -> tuple[str, ...]:
    variants: set[str] = set()
    for value in values:
        variants.update((value, quote(value, safe=""), quote_plus(value, safe="")))
    ordered = sorted(variants, key=lambda variant: (-len(variant), variant))
    return tuple(variant for variant in ordered if variant)


def _redact_variants(text: str, variants: tuple[str, ...]) -> tuple[str, int]:
    redaction_count = 0
    for variant in variants:
        count = text.count(variant)
        if count:
            redaction_count += count
            text = text.replace(variant, _REDACTED_VALUE)
    return text, redaction_count


def redact_deployment_secrets_with_count(
    text: str,
    secret_values: Any = None,
) -> tuple[str, int]:
    """Redact resolved secrets and return the number of replaced substrings."""

    return _redact_variants(text, _secret_variants(secret_values))


def redact_deployment_secret_values(
    value: Any,
    *,
    secret_values: Any = None,
) -> tuple[Any, int]:
    """Redact JSON-like caller data and report how many matches were changed.

    Without any secret to redact, *value* itself is returned uncopied.
    """

    variants = _secret_variants(secret_values)
    if not variants:
        return value, 0
    return _redact_value_variants(value, variants)


def _unique_redacted_key(redacted_key: Any, existing: Mapping[Any, Any]) -> Any:
    if redacted_key not in existing:
        return redacted_key
    suffix = 2
    candidate = f"{redacted_key}#{suffix}"
    while candidate in existing:
        suffix += 1
        candidate = f"{redacted_key}#{suffix}"
    return candidate


def _redact_value_variants(value: Any, variants: tuple[str, ...]) -> tuple[Any, int]:
    if isinstance(value, Mapping):
        redacted: dict[Any, Any] = {}
        redaction_count = 0
        for key, item in value.items():
            redacted_key: Any = key
            if isinstance(key, str):
                redacted_key, key_count = _redact_variants(key, variants)
                redaction_count += key_count
                redacted_key = _unique_redacted_key(redacted_key, redacted)
            redacted_item, item_count = _redact_value_variants(item, variants)
            redacted[redacted_key] = redacted_item
            redaction_count += item_count
        return redacted, redaction_count
    if isinstance(value, list | tuple):
        items: list[Any] = []
        redaction_count = 0
        for item in value:
            redacted_item, item_count = _redact_value_variants(item, variants)
            items.append(redacted_item)
            redaction_count += item_count
        return (tuple(items) if isinstance(value, tuple) else items), redaction_count
    if isinstance(value, str):
        return _redact_variants(value, variants)
    return value, 0


_MAX_SENSITIVE_MAPPING_DEPTH = 64


def redact_userinfo_in_text(text: str, *, _secrets_redacted: bool = False) -> str:
    """Strip userinfo and sensitive query values from URLs embedded in *text*.

    Used on stored YAML before it is returned to API clients so proxy
    credentials and URL-bearing tokens do not leak through ``GET /jobs/{id}``.
    """

    redacted = text if _secrets_redacted else redact_deployment_secrets(text)
    if "://" not in redacted:
        return redacted
    return _URL_IN_TEXT_RE.sub(
        lambda match: match.group(1)
        + redact_userinfo_in_url(match.group(2), _secrets_redacted=True),
        redacted,
    )


def _normalize_key(key: str) -> tuple[str, str]:
    lowered = key.lower()
    return lowered, lowered.replace("-", "").replace("_", "")


def _is_sensitive_parts(lowered: str, normalized: str) -> bool:
    return normalized in _SENSITIVE_EXACT_KEYS or any(
        part in lowered for part in _SENSITIVE_KEY_PARTS
    )


def _is_sensitive_key(key: str) -> bool:
    return _is_sensitive_parts(*_normalize_key(key))


def redact_sensitive_mapping(
    value: Any,
    *,
    secret_values: Any = None,
    max_depth: int = _MAX_SENSITIVE_MAPPING_DEPTH,
) -> Any:
    """Recursively redact common secret-bearing keys in JSON-like values."""
    if max_depth < 0:
        raise ValueError("max_depth must not be negative")
    active = _ACTIVE_DEPLOYMENT_SECRETS.get()
    if secret_values is None:
        variants = _variants_longest_first(active)
    else:
        explicit = tuple(item for item in secret_values if isinstance(item, str) and item)
        combined = explicit if not active or active == explicit else (*explicit, *active)
        variants = _variants_longest_first(combined)
    return _redact_sensitive_mapping(
        value,
        variants=variants,
        depth=0,
        max_depth=max_depth,
    )


def _is_secret_container_key(key: str) -> bool:
    return key.lower().replace("-", "").replace("_", "") in _SECRET_CONTAINER_KEYS


def _is_redacted_yaml_key(key: str) -> bool:
    return _is_sensitive_key(key) or _is_secret_container_key(key)


def _redact_mapping_key(
    key: Any,
    existing: dict[Any, Any],
    variants: tuple[str, ...],
) -> Any:
    if isinstance(key, str):
        redacted_key = _redact_variants(key, variants)[0] if variants else key
        return _unique_redacted_key(redacted_key, existing)
    return key


def _redact_sensitive_mapping(
    value: Any,
    *,
    variants: tuple[str, ...],
    depth: int,
    max_depth: int,
) -> Any:
    if isinstance(value, Mapping):
        if depth >= max_depth:
            return _REDACTED_VALUE
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            redacted_key = _redact_mapping_key(key, redacted, variants)
            lowered, normalized = _normalize_key(key if isinstance(key, str) else str(key))
            if _is_sensitive_parts(lowered, normalized):
                redacted[redacted_key] = _REDACTED_VALUE
            elif normalized in _SECRET_CONTAINER_KEYS and isinstance(item, Mapping):
                if variants:
                    container_redacted: dict[Any, Any] = {}
                    for inner_key in item:
                        redacted_inner_key = _redact_mapping_key(
                            inner_key, container_redacted, variants,
                        )
                        container_redacted[redacted_inner_key] = _REDACTED_VALUE
                    redacted[redacted_key] = container_redacted
                else:
                    redacted[redacted_key] = dict.fromkeys(item, _REDACTED_VALUE)
            else:
                redacted[redacted_key] = _redact_sensitive_mapping(
                    item,
                    variants=variants,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
        return redacted
    if isinstance(value, list | tuple):
        if depth >= max_depth:
            return _REDACTED_VALUE
        items = [
            _redact_sensitive_mapping(
                item,
                variants=variants,
                depth=depth + 1,
                max_depth=max_depth,
            )
            for item in value
        ]
        return tuple(items) if isinstance(value, tuple) else items
    if isinstance(value, str):
        redacted_text = _redact_variants(value, variants)[0] if variants else value
        return redact_userinfo_in_text(redacted_text, _secrets_redacted=True)
    return value


def _redact_sensitive_yaml_lines(text: str) -> str:
    """Best-effort fallback for invalid YAML that still contains key/value secrets."""
    lines: list[str] = []
    redacting_indent: int | None = None
    pending_sensitive_key_indent: int | None = None
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        newline = line[len(body) :]
        stripped = body.lstrip()
        indent = len(body) - len(stripped)

        if redacting_indent is not None:
            if stripped and indent <= redacting_indent:
                redacting_indent = None
            else:
                lines.append(f"{body[:indent]}{_REDACTED_VALUE}{newline}" if stripped else line)
                continue

        if pending_sensitive_key_indent is not None:
            if stripped.startswith(":"):
                prefix, _separator, value = body.partition(":")
                lines.append(f"{prefix}: {_REDACTED_VALUE}{newline}")
                if not value.strip() or value.strip() in {"|", ">"}:
                    redacting_indent = pending_sensitive_key_indent
                pending_sensitive_key_indent = None
                continue
            if stripped:
                pending_sensitive_key_indent = None

        if not stripped or stripped.startswith("#") or ":" not in body:
            if stripped.startswith(("? ", "- ? ")) and _is_redacted_yaml_key(
                _yaml_fallback_key_name(stripped)
            ):
                pending_sensitive_key_indent = indent
            lines.append(line)
            continue

        key, _separator, value = body.partition(":")
        key_name = _yaml_fallback_key_name(key)
        if not _is_redacted_yaml_key(key_name):
            lines.append(line)
            continue

        lines.append(f"{key}: {_REDACTED_VALUE}{newline}")
        if not value.strip() or value.strip() in {"|", ">"}:
            redacting_indent = indent
    return "".join(lines)


def _yaml_fallback_key_name(raw_key: str) -> str:
    key = raw_key.strip()
    for prefix in ("- ", "? "):
        if key.startswith(prefix):
            key = key[len(prefix) :].lstrip()
    return key.strip("'\"")


def redact_sensitive_config_text(text: str) -> str:
    """Redact userinfo and common secret keys from stored YAML config text."""
    redacted_text = redact_userinfo_in_text(text)
    try:
        data = yaml.load(redacted_text, Loader=ScrapeyardSafeLoader)
    except (TypeError, ValueError, YAMLError):
        return _redact_sensitive_yaml_lines(redacted_text)
    if not isinstance(data, dict | list):
        return redacted_text
    return yaml.safe_dump(redact_sensitive_mapping(data), sort_keys=False)


def _redact_query_part(part: str) -> str:
    key, separator, _value = part.partition("=")
    if not separator:
        return _REDACTED_VALUE if part else part
    key_text = unquote_plus(key)
    return f"{quote_plus(key_text)}={_REDACTED_VALUE}"


def _redact_query(query: str) -> str:
    if not query:
        return query
    parts = _QUERY_SEPARATOR_RE.split(query)
    return "".join(
        part if index % 2 else _redact_query_part(part) for index, part in enumerate(parts)
    )


def _redact_path_params(path: str) -> str:
    if ";" not in path:
        return path
    segments: list[str] = []
    for segment in path.split("/"):
        head, *params = segment.split(";")
        if not params:
            segments.append(segment)
            continue
        redacted_params = [_redact_query_part(param) for param in params]
        segments.append(";".join((head, *redacted_params)))
    return "/".join(segments)


def _strip_userinfo_fallback(url: str) -> str:
    match = _URL_AUTHORITY_RE.match(url)
    if match is None:
        return url
    prefix, authority, rest = match.groups()
    if "@" not in authority:
        return url
    return f"{prefix}{authority.rsplit('@', 1)[1]}{rest}"


def _redact_malformed_url(url: str) -> str:
    """Best-effort redaction for strings that urlparse cannot parse."""
    redacted = _strip_userinfo_fallback(url)
    before_fragment, fragment_separator, fragment = redacted.partition("#")
    head, query_separator, query = before_fragment.partition("?")
    if query_separator:
        before_fragment = f"{head}?{_redact_query(query)}"
    redacted_fragment = _REDACTED_VALUE if fragment else fragment
    return f"{before_fragment}{fragment_separator}{redacted_fragment}"


def redact_userinfo_in_url(url: str, *, _secrets_redacted: bool = False) -> str:
    """Return a diagnostic URL with userinfo, query values, and fragment removed."""

    if not _secrets_redacted:
        url = redact_deployment_secrets(url)

    try:
        parsed = urlparse(url)
    except ValueError:
        return _redact_malformed_url(url)
    redacted_path = _redact_path_params(parsed.path)
    redacted_params = _redact_query(parsed.params)
    redacted_query = _redact_query(parsed.query)
    redacted_fragment = _REDACTED_VALUE if parsed.fragment else parsed.fragment
    if (
        not parsed.username
        and not parsed.password
        and redacted_path == parsed.path
        and redacted_params == parsed.params
        and redacted_query == parsed.query
        and redacted_fragment == parsed.fragment
    ):
        return url
    netloc = parsed.netloc
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = host
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port:
            netloc = f"{host}:{port}"
    return urlunparse(
        parsed._replace(
            netloc=netloc,
            path=redacted_path,
            params=redacted_params,
            query=redacted_query,
            fragment=redacted_fragment,
        )
    )


def _split_url(url: str) -> SplitResult:
    try:
        return urlsplit(url)
    except ValueError as exc:
        raise UnsafeURLError("URL is malformed") from exc


def _parsed_host_label(parsed: SplitResult) -> str:
    try:
        raw_host = parsed.hostname
    except ValueError as exc:
        raise UnsafeURLError("URL is malformed") from exc
    if raw_host is None:
        return "unknown-host"
    literal = _folded_ip(raw_host.rstrip("."))
    if literal is not None:
        host = str(literal)
    else:
        host = canonical_hostname(raw_host)
        literal = _folded_ip(host)
        if literal is not None:
            host = str(literal)
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    scheme = parsed.scheme.lower()
    if port is None or (scheme, port) in _DEFAULT_SCHEME_PORTS:
        return host
    return f"{host}:{port}"


def url_host_label(url: str) -> str:
    """Return the canonical hostname[:non-default-port] URL identity.

    Hostnames are normalized to their lowercase ASCII IDNA form. Equivalent
    explicit default ports share an identity, while non-default ports remain
    separate origins for rate limiting and circuit isolation.
    """
    return _parsed_host_label(_split_url(url))


def canonical_url_key(url: str) -> str:
    """Return a normalized scheme/host/path/query identity with fragments stripped."""
    parsed = _split_url(url)
    return urlunsplit((
        parsed.scheme.lower(),
        _parsed_host_label(parsed),
        parsed.path or "/",
        parsed.query,
        "",
    ))
