"""Unit tests for proxy resolution and URL redaction."""

from __future__ import annotations

import httpx
import pytest
from scrapling.engines.toolbelt.navigation import construct_proxy_dict

from scrapeyard.config.schema import ProxyConfig
from scrapeyard.engine.proxy import normalize_proxy_url, redact_proxy_url, resolve_proxy
from tests.factories import make_target_config


@pytest.mark.parametrize(
    ("target_proxy", "job_proxy", "service_proxy", "expected"),
    [
        (None, None, "", None),
        (None, None, "http://svc:8080", "http://svc:8080"),
        (None, "http://job:9090", "http://svc:8080", "http://job:9090"),
        ("http://target:7070", "http://job:9090", "http://svc:8080", "http://target:7070"),
        ("http://target:7070", None, "http://svc:8080", "http://target:7070"),
        ("direct", "http://job:9090", "http://svc:8080", None),
        (None, "direct", "http://svc:8080", None),
        (None, None, "direct", None),
        (None, None, " direct ", None),
        (None, "http://job:9090", "", "http://job:9090"),
    ],
    ids=[
        "none-at-any-level",
        "service-only",
        "job-overrides-service",
        "target-overrides-job",
        "target-overrides-service",
        "direct-at-target",
        "direct-at-job",
        "direct-at-service",
        "direct-at-service-whitespace",
        "job-only",
    ],
)
def test_resolve_proxy_precedence(
    target_proxy: str | None,
    job_proxy: str | None,
    service_proxy: str,
    expected: str | None,
) -> None:
    target = make_target_config(**({"proxy": {"url": target_proxy}} if target_proxy else {}))
    job_cfg = ProxyConfig(url=job_proxy) if job_proxy else None
    assert resolve_proxy(target, job_cfg, service_proxy) == expected


def test_normalize_proxy_url_rejects_control_characters():
    with pytest.raises(ValueError, match="control characters"):
        normalize_proxy_url("http://proxy.example:8080/\x00")


@pytest.mark.parametrize("scheme", ["socks4", "socks4a", "socks5h"])
def test_normalize_proxy_url_rejects_schemes_not_shared_by_all_fetchers(scheme):
    with pytest.raises(ValueError, match="scheme"):
        normalize_proxy_url(f"{scheme}://proxy.example.com:1080")


@pytest.mark.parametrize("scheme", ["http", "https", "socks5"])
def test_every_admitted_proxy_scheme_constructs_basic_and_browser_transports(scheme):
    proxy_url = normalize_proxy_url(f"{scheme}://proxy.example.com:1080")
    transport = httpx.AsyncHTTPTransport(proxy=proxy_url, trust_env=False)
    assert transport is not None
    assert construct_proxy_dict(proxy_url) == {
        "server": f"{scheme}://proxy.example.com:1080",
        "username": "",
        "password": "",
    }


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("http://user:pass@gate.example.com:7777", "gate.example.com:7777"),
        ("http://gate.example.com:7777", "gate.example.com:7777"),
        ("http://gate.example.com", "gate.example.com"),
        ("socks5://user:pass@proxy.example.com:1080", "proxy.example.com:1080"),
        ("http://user:pass@gate.example.com:bad", "gate.example.com"),
    ],
    ids=["with-creds", "without-creds", "without-port", "socks5", "invalid-port"],
)
def test_redact_proxy_url(raw_url: str, expected: str) -> None:
    assert redact_proxy_url(raw_url) == expected
