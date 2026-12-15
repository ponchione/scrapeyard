"""Unit tests for ServiceSettings and get_settings()."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from scrapeyard.common.settings import ServiceSettings


@pytest.mark.parametrize(
    "field",
    [
        "storage_retention_days",
        "storage_max_results_per_job",
        "storage_orphan_grace_seconds",
    ],
)
def test_result_retention_settings_reject_zero(field):
    with pytest.raises(ValidationError):
        ServiceSettings(**{field: 0})


@pytest.mark.parametrize(
    "field",
    [
        "sync_poll_delay_seconds",
        "basic_fetch_timeout_seconds",
        "workers_cancellation_grace_seconds",
        "workers_redis_connect_timeout_seconds",
        "run_max_duration_seconds",
        "webhook_client_cache_idle_ttl_seconds",
        "storage_cleanup_interval_seconds",
        "storage_cleanup_cycle_max_seconds",
        "storage_cleanup_catchup_delay_seconds",
        "circuit_breaker_inactive_ttl_seconds",
    ],
)
@pytest.mark.parametrize("value", ["inf", "+inf", "-inf", "nan"])
def test_rejects_non_finite_service_float_from_environment(field, value):
    env_name = f"SCRAPEYARD_{field.upper()}"
    with patch.dict(os.environ, {env_name: value}):
        with pytest.raises(ValidationError, match="finite number"):
            ServiceSettings()


def test_proxy_url_from_env(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_PROXY_URL", " http://93.184.216.34:7777 ")

    settings = ServiceSettings()
    assert settings.proxy_url == "http://93.184.216.34:7777"


def test_proxy_url_from_env_rejects_private_runtime_endpoint(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_PROXY_URL", "http://127.0.0.1:8080")

    with pytest.raises(ValidationError, match="non-public"):
        ServiceSettings()


def test_proxy_url_from_env_rejects_invalid_url(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_PROXY_URL", "file:///tmp/proxy.sock")

    with pytest.raises(ValidationError, match="Proxy URL scheme"):
        ServiceSettings()


@pytest.mark.parametrize(
    ("proxy_url", "message"),
    [
        ("http://gate.example.com/a path", "whitespace"),
        ("http://gate.example.com\\@127.0.0.1:8080", "backslashes"),
        ("http://%31%32%37.0.0.1:8080", "percent escapes"),
    ],
)
def test_proxy_url_from_env_rejects_ambiguous_url_syntax(monkeypatch, proxy_url, message):
    monkeypatch.setenv("SCRAPEYARD_PROXY_URL", proxy_url)

    with pytest.raises(ValidationError, match=message):
        ServiceSettings()


def test_admin_read_default_limit_cannot_exceed_max(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_ADMIN_READ_DEFAULT_LIMIT", "50")
    monkeypatch.setenv("SCRAPEYARD_ADMIN_READ_MAX_LIMIT", "25")

    with pytest.raises(ValidationError, match="admin_read_default_limit"):
        ServiceSettings()


@pytest.mark.parametrize(
    "name",
    [
        "WORKERS_QUEUED_CLAIM_TIMEOUT_SECONDS",
        "WORKERS_RUNNING_HEARTBEAT_TIMEOUT_SECONDS",
        "WORKERS_HEARTBEAT_INTERVAL_SECONDS",
    ],
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_worker_lease_settings_reject_non_positive_values(
    monkeypatch,
    name,
    value,
):
    monkeypatch.setenv(f"SCRAPEYARD_{name}", value)

    with pytest.raises(ValidationError):
        ServiceSettings()


def test_heartbeat_interval_must_be_safely_shorter_than_running_timeout(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_WORKERS_RUNNING_HEARTBEAT_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("SCRAPEYARD_WORKERS_HEARTBEAT_INTERVAL_SECONDS", "31")

    with pytest.raises(ValidationError, match="one third"):
        ServiceSettings()


def test_queue_payload_ttl_must_cover_claim_and_reconciliation_window(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_WORKERS_QUEUED_CLAIM_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv(
        "SCRAPEYARD_WORKERS_QUEUED_RECONCILIATION_INTERVAL_SECONDS",
        "60",
    )
    monkeypatch.setenv("SCRAPEYARD_WORKERS_QUEUE_PAYLOAD_TTL_SECONDS", "360")

    with pytest.raises(ValidationError, match="payload_ttl"):
        ServiceSettings()


@pytest.mark.parametrize(
    "name",
    [
        "WEBHOOK_MAX_DELIVERY_ATTEMPTS",
        "WEBHOOK_MAX_DELIVERY_AGE_SECONDS",
        "WEBHOOK_DISPATCH_CONCURRENCY",
        "WEBHOOK_DISPATCH_BATCH_SIZE",
        "WEBHOOK_DELIVERED_RETENTION_DAYS",
        "WEBHOOK_FAILED_RETENTION_DAYS",
    ],
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_webhook_retry_settings_reject_non_positive_values(monkeypatch, name, value):
    monkeypatch.setenv(f"SCRAPEYARD_{name}", value)

    with pytest.raises(ValidationError):
        ServiceSettings()


@pytest.mark.parametrize(
    ("name", "largest"),
    [("WEBHOOK_MAX_DELIVERY_ATTEMPTS", 100), ("WEBHOOK_MAX_DELIVERY_AGE_SECONDS", 30 * 86400)],
)
def test_webhook_retry_settings_are_bounded_where_they_would_overflow(monkeypatch, name, largest):
    monkeypatch.setenv(f"SCRAPEYARD_{name}", str(largest))
    ServiceSettings()
    monkeypatch.setenv(f"SCRAPEYARD_{name}", str(largest + 1))

    with pytest.raises(ValidationError):
        ServiceSettings()


def test_webhook_batch_size_must_cover_dispatch_concurrency(monkeypatch):
    monkeypatch.setenv("SCRAPEYARD_WEBHOOK_DISPATCH_CONCURRENCY", "5")
    monkeypatch.setenv("SCRAPEYARD_WEBHOOK_DISPATCH_BATCH_SIZE", "4")

    with pytest.raises(ValidationError, match="batch_size"):
        ServiceSettings()


@pytest.mark.parametrize(
    "field",
    [
        "history_adhoc_job_retention_days",
        "history_scheduled_run_retention_days",
        "history_scheduled_run_retention_count",
        "history_error_retention_days",
        "history_webhook_tombstone_retention_days",
        "history_adhoc_job_cleanup_batch_size",
        "history_scheduled_run_cleanup_batch_size",
        "history_error_cleanup_batch_size",
    ],
)
def test_history_retention_settings_reject_zero(field):
    with pytest.raises(ValidationError):
        ServiceSettings(**{field: 0})


def test_secret_reference_allowlist_defaults_to_deny_all():
    settings = ServiceSettings(secret_reference_allowlist="")

    assert settings.parsed_secret_reference_allowlist() == {}


def test_secret_reference_allowlist_parses_project_and_shared_names():
    settings = ServiceSettings(
        secret_reference_allowlist=(
            '{"catalog":["SCRAPEYARD_SECRET_PROXY"],"*":["SCRAPEYARD_SECRET_SHARED"]}'
        )
    )

    assert settings.parsed_secret_reference_allowlist() == {
        "catalog": frozenset({"SCRAPEYARD_SECRET_PROXY"}),
        "*": frozenset({"SCRAPEYARD_SECRET_SHARED"}),
    }


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        '{"catalog":"SCRAPEYARD_SECRET_PROXY"}',
        '{"catalog":["NOT_A_SECRET"]}',
        '{"../catalog":["SCRAPEYARD_SECRET_PROXY"]}',
        '{"catalog":["SCRAPEYARD_SECRET_PROXY","SCRAPEYARD_SECRET_PROXY"]}',
    ],
)
def test_secret_reference_allowlist_rejects_invalid_policies(raw):
    with pytest.raises(ValidationError, match="SECRET_REFERENCE_ALLOWLIST|secret-reference"):
        ServiceSettings(secret_reference_allowlist=raw)


def test_allowed_hosts_are_read_in_the_form_a_host_header_is_compared_in():
    settings = ServiceSettings(allowed_hosts=" Scrapeyard.Example. ,127.0.0.1,[::1],172.30.0.250,")

    assert settings.parsed_allowed_hosts() == frozenset(
        {"scrapeyard.example", "127.0.0.1", "::1", "172.30.0.250"}
    )
    assert ServiceSettings(allowed_hosts="").parsed_allowed_hosts() == frozenset()


@pytest.mark.parametrize(
    "raw",
    [
        "127.0.0.1,scrapeyard.example:443",
        "127.0.0.1,https://scrapeyard.example",
        "127.0.0.1,*.example",
        "127.0.0.1,scrapeyard.example/health",
        "127.0.0.1,user@scrapeyard.example",
    ],
)
def test_allowed_hosts_refuse_anything_but_a_bare_name_or_address(raw):
    with pytest.raises(ValidationError, match="SCRAPEYARD_ALLOWED_HOSTS entries"):
        ServiceSettings(allowed_hosts=raw)


def test_allowed_hosts_must_keep_the_health_check_answered():
    with pytest.raises(ValidationError, match="must include 127.0.0.1"):
        ServiceSettings(allowed_hosts="scrapeyard.example,localhost")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RUN_MAX_DURATION_SECONDS", "0"),
        ("RUN_MAX_DURATION_SECONDS", "-1"),
        ("RUN_MAX_FETCHED_BYTES", "0"),
        ("RUN_MAX_EXTRACTED_RECORDS", "0"),
        ("RUN_MAX_SERIALIZED_RESULT_BYTES", "4095"),
        ("RUN_MAX_BROWSER_DEBUG_BYTES", "0"),
        ("TRANSFORM_REGEX_TIMEOUT_SECONDS", "0"),
        ("TRANSFORM_REGEX_MAX_PATTERN_BYTES", "0"),
        ("TRANSFORM_MAX_PIPELINE_STEPS", "0"),
        ("TRANSFORM_MAX_VALUE_BYTES", "1023"),
    ],
)
def test_aggregate_run_budgets_reject_nonsensical_values(monkeypatch, name, value):
    monkeypatch.setenv(f"SCRAPEYARD_{name}", value)

    with pytest.raises(ValidationError):
        ServiceSettings()


class TestInitRateLimiter:
    """Verify init_rate_limiter selects the right implementation."""

    def test_returns_local_when_redis_is_none(self):
        from scrapeyard.api.dependencies import init_rate_limiter, reset_rate_limiter
        from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter

        try:
            limiter = init_rate_limiter(redis=None)
            assert isinstance(limiter, LocalDomainRateLimiter)
        finally:
            reset_rate_limiter()

    def test_returns_local_when_shared_disabled(self, monkeypatch):
        monkeypatch.setenv("SCRAPEYARD_DOMAIN_RATE_LIMIT_SHARED", "false")
        from unittest.mock import MagicMock

        from scrapeyard.api.dependencies import init_rate_limiter, reset_rate_limiter
        from scrapeyard.common.settings import get_settings
        from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter

        get_settings.cache_clear()
        try:
            limiter = init_rate_limiter(redis=MagicMock())
            assert isinstance(limiter, LocalDomainRateLimiter)
        finally:
            reset_rate_limiter()
            get_settings.cache_clear()

    def test_returns_redis_when_shared_and_redis_provided(self):
        from unittest.mock import MagicMock

        from scrapeyard.api.dependencies import init_rate_limiter, reset_rate_limiter
        from scrapeyard.engine.rate_limiter import RedisDomainRateLimiter

        try:
            limiter = init_rate_limiter(redis=MagicMock())
            assert isinstance(limiter, RedisDomainRateLimiter)
        finally:
            reset_rate_limiter()
