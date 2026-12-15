"""Opt-in browser subrequest blocking: third-party hosts and URL patterns."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from scrapeyard.common.traffic import host_site, url_hostname, url_site
from scrapeyard.engine.url_guard import UnsafeURLError, canonical_hostname

_CONSECUTIVE_STARS = re.compile(r"\*+")


def _normalize_hostname(hostname: str) -> str:
    normalized = hostname.lower().rstrip(".")
    if normalized and not normalized.isascii():
        with suppress(UnsafeURLError):
            normalized = canonical_hostname(normalized)
    return normalized


def glob_matches(parts: tuple[str, ...], text: str) -> bool:
    """Match a ``*``-only glob, split on ``*``, against all of *text*.

    Every other character is literal. Middle parts are found left to right, so
    a match never backtracks.
    """
    if len(parts) == 1:
        return text == parts[0]
    first, last = parts[0], parts[-1]
    if (
        len(text) < len(first) + len(last)
        or not text.startswith(first)
        or not text.endswith(last)
    ):
        return False
    position, end = len(first), len(text) - len(last)
    for idx in range(1, len(parts) - 1):
        part = parts[idx]
        index = text.find(part, position, end)
        if index < 0:
            return False
        position = index + len(part)
    return True


@dataclass(frozen=True, slots=True)
class SubrequestFilter:
    """Decide which browser subrequests of one target are aborted before sending."""

    site: str | None
    block_third_party: bool
    allow_hosts: tuple[str, ...]
    url_patterns: tuple[tuple[str, ...], ...]
    allow_hosts_exact: frozenset[str] = field(init=False)
    allow_suffixes: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        normalized = tuple(
            host for raw in self.allow_hosts if (host := _normalize_hostname(raw))
        )
        object.__setattr__(self, "allow_hosts_exact", frozenset(normalized))
        object.__setattr__(self, "allow_suffixes", tuple(f".{host}" for host in normalized))

    @classmethod
    def for_target(cls, browser: Any, target_url: str) -> SubrequestFilter | None:
        """Build the target's filter, or ``None`` when no blocking is configured."""
        if not browser.block_third_party and not browser.block_url_patterns:
            return None
        return cls(
            site=url_site(target_url),
            block_third_party=browser.block_third_party,
            allow_hosts=tuple(browser.third_party_allow_hosts),
            url_patterns=tuple(
                tuple(_CONSECUTIVE_STARS.split(pattern))
                for pattern in browser.block_url_patterns
            ),
        )

    def _allowed(self, hostname: str) -> bool:
        return hostname in self.allow_hosts_exact or hostname.endswith(self.allow_suffixes)

    def blocks(self, url: str) -> bool:
        if self.block_third_party and self.site is not None:
            raw_hostname = url_hostname(url)
            if raw_hostname is not None:
                hostname = _normalize_hostname(raw_hostname)
                if (
                    hostname
                    and host_site(hostname) != self.site
                    and not self._allowed(hostname)
                ):
                    return True
        return any(glob_matches(parts, url) for parts in self.url_patterns)
