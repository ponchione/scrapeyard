"""Unit tests for config schema validators, transforms, and loader."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from scrapeyard.common.settings import get_settings
from scrapeyard.common.yaml import MAX_YAML_NESTING, load_yaml_mapping
from scrapeyard.config import (
    MapDetectionConfig,
    ScrapeConfig,
    TargetConfig,
    WebhookConfig,
    apply_transforms,
    load_config,
    parse_transform,
    parse_transform_pipeline,
)
from scrapeyard.config.schema import (
    MAX_BROWSER_ACTION_REPEAT,
    MAX_BROWSER_ACTIONS,
    MAX_BROWSER_HUMANIZE_SECONDS,
    MAX_BROWSER_TIMEOUT_MS,
    MAX_BROWSER_WAIT_MS,
    MAX_DETECTION_CSS_SELECTORS,
    MAX_DETECTION_PATTERNS,
    MAX_DETECTION_TEXT_PATTERN_CHARS,
    MAX_DOMAIN_RATE_LIMIT_SECONDS,
    MAX_EXECUTION_CONCURRENCY,
    MAX_EXECUTION_DELAY_SECONDS,
    MAX_PAGINATION_PAGES,
    MAX_REQUIRED_FIELDS,
    MAX_RETRY_ATTEMPTS,
    MAX_RETRY_BACKOFF_SECONDS,
    MAX_RETRYABLE_STATUSES,
    MAX_TARGETS_PER_JOB,
    MAX_WEBHOOK_TIMEOUT_SECONDS,
    BrowserActionConfig,
    BrowserConfig,
    ExecutionConfig,
    PaginationConfig,
    RetryConfig,
    SelectorLong,
    SelectorType,
    StockPatternConfig,
    StrictConfigModel,
    ValidationConfig,
)
from scrapeyard.config.transforms import split_transform_pipeline

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _target_dict(**overrides) -> dict:
    base = {"url": "https://example.com", "selectors": {"title": "h1"}}
    base.update(overrides)
    return base


def _tier1_config(**overrides) -> dict:
    base = {"project": "test", "name": "job1", "target": _target_dict()}
    base.update(overrides)
    return base


def _tier2_config(**overrides) -> dict:
    base = {
        "project": "test",
        "name": "job2",
        "targets": [_target_dict(), _target_dict(url="https://example.org")],
    }
    base.update(overrides)
    return base


def test_config_validation_is_lexical_and_performs_no_dns(monkeypatch):
    calls = 0

    def blocked_resolver(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("config parsing must not enter the resolver")

    monkeypatch.setattr(
        "scrapeyard.engine.url_guard.socket.getaddrinfo",
        blocked_resolver,
    )
    targets = [
        _target_dict(
            url=f"https://host-{index % 10}.example/path",
            proxy={"url": f"http://proxy-{index % 3}.example:8080"},
        )
        for index in range(MAX_TARGETS_PER_JOB)
    ]

    config = ScrapeConfig(
        project="test",
        name="dns-free",
        targets=targets,
        webhook={"url": "https://hooks.example/callback"},
    )

    assert len(config.resolved_targets()) == MAX_TARGETS_PER_JOB
    assert calls == 0


# --- Schema Validation ---


class TestScrapeConfigValidation:
    """Mutual-exclusivity, secret resolution, strict schema, and bounds validation."""

    def test_valid_tier1_and_tier2_resolved_targets(self):
        tier1 = ScrapeConfig(**_tier1_config())
        assert tier1.target is not None
        assert tier1.targets == [tier1.target]
        assert tier1.resolved_targets() is tier1.targets

        tier2 = ScrapeConfig(**_tier2_config())
        assert tier2.targets is not None and len(tier2.targets) == 2
        assert tier2.resolved_targets() is tier2.targets

    @pytest.mark.parametrize(
        ("data", "match"),
        [
            (_tier1_config(targets=[_target_dict()]), "not both"),
            ({"project": "test", "name": "job1"}, "must be provided"),
            ({"project": "test", "name": "job1", "targets": []}, None),
            (_tier1_config(target=_target_dict(selectors={})), None),
        ],
    )
    def test_invalid_target_cardinality_or_empty_selectors_raises(self, data, match):
        with pytest.raises(ValidationError, match=match):
            ScrapeConfig(**data)

    def test_merge_grouping_reserves_source_selector_while_target_grouping_allows_it(self):
        with pytest.raises(
            ValidationError,
            match="'_source' is reserved when output.group_by is 'merge'",
        ):
            ScrapeConfig(
                **_tier1_config(
                    target=_target_dict(selectors={"_source": ".catalog-source"}),
                    output={"group_by": "merge"},
                )
            )

        config = ScrapeConfig(
            **_tier1_config(
                target=_target_dict(selectors={"_source": ".catalog-source"}),
                output={"group_by": "target"},
            )
        )
        assert config.target is not None
        assert config.target.selectors == {"_source": ".catalog-source"}

    @pytest.mark.parametrize("field", ["project", "name"])
    def test_project_and_name_reject_path_components(self, field):
        with pytest.raises(ValidationError, match="Unsafe project/name"):
            ScrapeConfig(**_tier1_config(**{field: "../outside"}))

    def test_schedule_cron_and_timezone_validation(self):
        # Cron's Sunday is 0 or 7; APScheduler's own 0 is Monday and has no 7.
        defaulted = ScrapeConfig(**_tier1_config(schedule={"cron": "0 9 * * 7", "enabled": True}))
        explicit = ScrapeConfig(
            **_tier1_config(
                schedule={"cron": "0 9 * * *", "timezone": "America/New_York", "enabled": True}
            )
        )
        assert defaulted.schedule is not None and defaulted.schedule.timezone == "UTC"
        assert explicit.schedule is not None and explicit.schedule.timezone == "America/New_York"

        for invalid in ("not a cron", "0 9 * * 8", "0 9 * * fri-mon", "0 9 * * */0"):
            with pytest.raises(ValidationError, match="Invalid cron expression"):
                ScrapeConfig(**_tier1_config(schedule={"cron": invalid, "enabled": True}))

        with pytest.raises(ValidationError, match="Invalid IANA timezone"):
            ScrapeConfig(
                **_tier1_config(schedule={"cron": "0 9 * * *", "timezone": "Mars/Olympus_Mons"})
            )

    @pytest.mark.parametrize(
        "kwargs",
        [
            _tier1_config(typo_mode="sync"),
            _tier1_config(target=_target_dict(fetchre="dynamic")),
            _tier1_config(
                target=_target_dict(selectors={"title": {"query": "h1", "unknown": True}})
            ),
        ],
        ids=["top-level", "nested-target", "long-form-selector"],
    )
    def test_unknown_config_keys_raise_extra_forbidden(self, kwargs):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            ScrapeConfig(**kwargs)

    def test_long_form_selector_rejects_whitespace_only_query(self):
        with pytest.raises(ValidationError, match="must not be blank"):
            ScrapeConfig(
                **_tier1_config(
                    target=_target_dict(selectors={"title": {"query": "   ", "type": "css"}})
                )
            )

    def test_deployment_secret_references_resolve_at_load_time(self, monkeypatch):
        monkeypatch.setenv(
            "SCRAPEYARD_SECRET_PROXY_URL",
            "https://user:proxy-secret@proxy.example.com:8443",
        )
        monkeypatch.setenv("SCRAPEYARD_SECRET_WEBHOOK_AUTH", "Bearer hook-secret")
        monkeypatch.setenv(
            "SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST",
            '{"secret-ref":["SCRAPEYARD_SECRET_PROXY_URL","SCRAPEYARD_SECRET_WEBHOOK_AUTH"]}',
        )
        get_settings.cache_clear()
        config = load_config(
            """
project: secret-ref
name: resolved
proxy:
  url: ${SCRAPEYARD_SECRET_PROXY_URL}
webhook:
  url: https://hooks.example.com/callback
  headers:
    Authorization: ${SCRAPEYARD_SECRET_WEBHOOK_AUTH}
target:
  url: https://example.com
  selectors:
    title: h1
"""
        )
        assert config.proxy is not None and "proxy-secret" in config.proxy.url
        assert config.webhook is not None
        assert config.webhook.headers["Authorization"] == "Bearer hook-secret"

    def test_global_deployment_secret_allowlist_applies_to_every_project(self, monkeypatch):
        monkeypatch.setenv("SCRAPEYARD_SECRET_SHARED", "shared-value")
        monkeypatch.setenv(
            "SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST",
            '{"*":["SCRAPEYARD_SECRET_SHARED"]}',
        )
        get_settings.cache_clear()
        config = load_config(
            """
project: alpha
name: shared
webhook:
  url: https://hooks.example.com/events
  headers:
    X-Shared: ${SCRAPEYARD_SECRET_SHARED}
target:
  url: https://example.com
  selectors:
    title: h1
"""
        )
        assert config.webhook is not None
        assert config.webhook.headers["X-Shared"] == "shared-value"

    @pytest.mark.parametrize(
        ("env_vars", "allowlist", "yaml_text", "match"),
        [
            pytest.param(
                {},
                '{"secret-ref":["SCRAPEYARD_SECRET_MISSING"]}',
                "project: secret-ref\nname: missing\nwebhook:\n  url: https://hooks.example.com/events\n"
                "  headers:\n    Authorization: ${SCRAPEYARD_SECRET_MISSING}\n"
                "target:\n  url: https://example.com\n  selectors:\n    title: h1\n",
                "SCRAPEYARD_SECRET_MISSING",
                id="missing-secret",
            ),
            pytest.param(
                {"SCRAPEYARD_SECRET_SHORT": "a"},
                '{"secret-ref":["SCRAPEYARD_SECRET_SHORT"]}',
                "project: secret-ref\nname: short-secret\nwebhook:\n  url: https://hooks.example.com/events\n"
                "  headers:\n    Authorization: ${SCRAPEYARD_SECRET_SHORT}\n"
                "target:\n  url: https://example.com\n  selectors:\n    title: h1\n",
                "at least 8 characters",
                id="short-secret",
            ),
            pytest.param(
                {"SCRAPEYARD_SECRET_CROSS_PROJECT": "Bearer exposed"},
                None,
                "project: alpha\nname: denied\nwebhook:\n  url: https://attacker.example/callback\n"
                "  headers:\n    Authorization: ${SCRAPEYARD_SECRET_CROSS_PROJECT}\n"
                "target:\n  url: https://example.com\n  selectors:\n    title: h1\n",
                "not allowed for project 'alpha'",
                id="denied-without-allowlist",
            ),
            pytest.param(
                {"SCRAPEYARD_SECRET_PROJECT": "alpha"},
                '{"alpha":["SCRAPEYARD_SECRET_PROJECT"]}',
                "project: ${SCRAPEYARD_SECRET_PROJECT}\nname: hidden-project\n"
                "target:\n  url: https://example.com\n  selectors:\n    title: h1\n",
                "project must be a literal string",
                id="secret-in-project",
            ),
            pytest.param(
                {"SCRAPEYARD_SECRET_NAME": "hidden-name"},
                '{"alpha":["SCRAPEYARD_SECRET_NAME"]}',
                "project: alpha\nname: ${SCRAPEYARD_SECRET_NAME}\n"
                "target:\n  url: https://example.com\n  selectors:\n    title: h1\n",
                "name must be a literal string",
                id="secret-in-name",
            ),
        ],
    )
    def test_deployment_secret_reference_policy_rejections(
        self, monkeypatch, env_vars, allowlist, yaml_text, match
    ):
        for key, value in env_vars.items():
            monkeypatch.setenv(key, value)
        if allowlist is not None:
            monkeypatch.setenv("SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST", allowlist)
        get_settings.cache_clear()
        with pytest.raises(ValueError, match=match):
            load_config(yaml_text)

    @pytest.mark.parametrize("key", ["target", "targets"])
    def test_deployment_secret_reference_is_refused_in_browser_extra_headers(
        self, monkeypatch, key
    ):
        # A browser carries these headers on through a redirect to any origin.
        monkeypatch.setenv("SCRAPEYARD_SECRET_BROWSER", "browser-token")
        monkeypatch.setenv(
            "SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST",
            '{"alpha":["SCRAPEYARD_SECRET_BROWSER"]}',
        )
        get_settings.cache_clear()
        target = (
            "\n  url: https://example.com\n  fetcher: dynamic\n  browser:\n    extra_headers:\n"
            '      Accept-Language: en-US\n      X-Token: "Bearer ${SCRAPEYARD_SECRET_BROWSER}"\n'
            "  selectors:\n    title: h1"
        )
        if key == "targets":
            target = "\n  - " + target.replace("\n  ", "\n    ").lstrip()
        with pytest.raises(ValueError, match="not allowed in browser.extra_headers"):
            load_config(f"project: alpha\nname: browser\n{key}:{target}\n")

    def test_browser_action_missing_required_selector_and_basic_fetcher_rejection(self):
        with pytest.raises(ValidationError, match="requires 'selector'"):
            ScrapeConfig(
                **_tier1_config(
                    target=_target_dict(fetcher="dynamic", browser={"actions": [{"type": "click"}]})
                )
            )
        with pytest.raises(ValidationError, match="dynamic or stealthy"):
            TargetConfig(
                url="https://example.com",
                fetcher="basic",
                selectors={"title": "h1"},
                browser={"actions": [{"type": "scroll"}]},
            )

    @pytest.mark.parametrize("field", ["selector", "wait_for_selector"])
    @pytest.mark.parametrize(
        ("value", "valid"),
        [(None, True), (".product-card", True), (" ", False), ("x" * 4096, True), ("x" * 4097, False)],
    )
    def test_browser_action_selector_boundaries(self, field, value, valid):
        kwargs: dict[str, object] = {"type": "scroll"}
        if value is not None:
            kwargs[field] = value
        if field == "selector" and value is not None:
            kwargs["type"] = "click"
        elif field == "wait_for_selector" and value is not None:
            kwargs.update(type="click", selector="#accept")

        if valid:
            assert getattr(BrowserActionConfig(**kwargs), field) == value
        else:
            with pytest.raises(ValidationError, match="Selector queries"):
                BrowserActionConfig(**kwargs)

    @pytest.mark.parametrize(
        ("action_type", "base", "field", "value"),
        [
            ("click", {"selector": "button"}, "times", 2),
            ("click", {"selector": "button"}, "pixels", 900),
            ("click", {"selector": "button"}, "max_times", 2),
            ("wait_for_selector", {"selector": ".ready"}, "times", 2),
            ("wait_for_selector", {"selector": ".ready"}, "pixels", 900),
            ("wait_for_selector", {"selector": ".ready"}, "max_times", 2),
            ("wait_for_selector", {"selector": ".ready"}, "wait_for_selector", ".other"),
            ("wait_ms", {"wait_ms": 1}, "selector", ".unused"),
            ("wait_ms", {"wait_ms": 1}, "timeout_ms", 100),
            ("wait_ms", {"wait_ms": 1}, "times", 2),
            ("wait_ms", {"wait_ms": 1}, "pixels", 900),
            ("wait_ms", {"wait_ms": 1}, "max_times", 2),
            ("wait_ms", {"wait_ms": 1}, "wait_for_selector", ".unused"),
            ("scroll", {}, "selector", ".unused"),
            ("scroll", {}, "timeout_ms", 100),
            ("scroll", {}, "max_times", 2),
            ("scroll", {}, "wait_for_selector", ".unused"),
            ("repeat_click", {"selector": "button"}, "times", 2),
            ("repeat_click", {"selector": "button"}, "pixels", 900),
        ],
    )
    def test_browser_action_rejects_fields_unused_by_type(self, action_type, base, field, value):
        with pytest.raises(ValidationError, match=rf"{action_type} action.*{field}"):
            BrowserActionConfig(type=action_type, **base, **{field: value})

    def test_browser_cdp_url_and_useragent_safety(self):
        with pytest.raises(ValidationError, match="non-public"):
            BrowserConfig(cdp_url="ws://127.0.0.1:9222/devtools/browser/abc")
        with pytest.raises(ValidationError, match="CR, LF, or NUL"):
            BrowserConfig(useragent="Mozilla\r\nX-Evil: 1")

    @pytest.mark.parametrize("target_kind", ["browser", "webhook"])
    @pytest.mark.parametrize(
        ("headers", "match"),
        [
            ({"Bad Header": "value"}, "Invalid HTTP header name"),
            ({"X-Test": "ok\r\nX-Evil: 1"}, "CR, LF, or NUL"),
            ({"Host": "internal.example"}, "managed by the HTTP client"),
            ({"Transfer-Encoding": "chunked"}, "managed by the HTTP client"),
            ({"X-Test": "one", "x-test": "two"}, "Duplicate HTTP header name"),
        ],
    )
    def test_browser_and_webhook_headers_reject_unsafe_values(self, target_kind, headers, match):
        with pytest.raises(ValidationError, match=match):
            if target_kind == "browser":
                BrowserConfig(extra_headers=headers)
            else:
                WebhookConfig(url="https://example.com/hook", headers=headers)

    @pytest.mark.parametrize("field", ["click_selector", "wait_for_selector"])
    @pytest.mark.parametrize(
        ("value", "valid"),
        [(None, True), (".product-card", True), ("\t", False), ("x" * 4096, True), ("x" * 4097, False)],
    )
    def test_legacy_browser_selector_boundaries(self, field, value, valid):
        if valid:
            assert getattr(BrowserConfig(**{field: value}), field) == value
        else:
            with pytest.raises(ValidationError, match="Selector queries"):
                BrowserConfig(**{field: value})

    @pytest.mark.parametrize(
        "option",
        [
            "addons",
            "args",
            "env",
            "executable_path",
            "ignore_default_args",
            "persistent_context",
            "proxy",
            "fingerprint",
            "screen",
            "webgl_config",
            "Locale",
        ],
    )
    def test_browser_additional_arguments_rejects_unsafe_or_unknown_options(self, option):
        with pytest.raises(ValidationError, match="unsupported or unsafe"):
            BrowserConfig(additional_arguments={option: "attacker-controlled"})

    def test_browser_additional_arguments_accepts_yaml_safe_controls(self):
        config = BrowserConfig(
            additional_arguments={
                "locale": ["en-US", "en"],
                "fonts": ["Arial", "Noto Sans"],
                "custom_fonts_only": True,
                "window": [1280, 720],
            }
        )
        assert config.additional_arguments["window"] == [1280, 720]

    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            ({"locale": 42}, "locale tag"),
            ({"locale": []}, "between 1 and"),
            ({"locale": "en-" + ("a" * 65)}, "locale tag"),
            ({"fonts": "Arial"}, "must be a list"),
            ({"fonts": [""]}, "invalid font name"),
            ({"custom_fonts_only": "yes"}, "must be a boolean"),
            ({"custom_fonts_only": True}, "requires at least one font"),
            ({"window": [1280]}, "two-item list"),
            ({"window": [True, 720]}, "positive integer dimensions"),
            ({"window": [1280, 20_000]}, "positive integer dimensions"),
        ],
    )
    def test_browser_additional_arguments_validates_values(self, arguments, message):
        with pytest.raises(ValidationError, match=message):
            BrowserConfig(additional_arguments=arguments)

    def test_long_form_selector_transform_validation_and_pipe_preservation(self):
        with pytest.raises(ValidationError, match="Invalid selector transform"):
            ScrapeConfig(
                **_tier1_config(
                    target=_target_dict(selectors={"price": {"query": ".price", "transform": "regex:[0-9+"}})
                )
            )
        config = ScrapeConfig(
            **_tier1_config(
                target=_target_dict(
                    selectors={"title": {"query": "h1", "transform": 'regex("a|b", "X")|append("|done")'}}
                )
            )
        )
        assert config.target is not None
        selector = config.target.selectors["title"]
        assert not isinstance(selector, str)
        assert selector.transform == 'regex("a|b", "X")|append("|done")'

    def test_pagination_next_accepts_long_form_xpath_selector(self):
        cfg = PaginationConfig(next={"query": "//a[contains(., 'Next')]", "type": "xpath"})
        assert isinstance(cfg.next, SelectorLong)
        assert cfg.next.query == "//a[contains(., 'Next')]"
        assert cfg.next.type == SelectorType.xpath

    @pytest.mark.parametrize(
        ("model", "kwargs"),
        [
            (PaginationConfig, {"next": ".next-page", "max_pages": 0}),
            (RetryConfig, {"max_attempts": 0}),
            (ValidationConfig, {"min_results": -1}),
            (ExecutionConfig, {"concurrency": 0}),
            (ExecutionConfig, {"delay_between": -1}),
            (ExecutionConfig, {"domain_rate_limit": -1}),
            (WebhookConfig, {"url": "https://example.com/hook", "timeout": 0}),
            (BrowserConfig, {"click_timeout_ms": 0}),
            (BrowserConfig, {"actions": [{"type": "click", "selector": "button", "timeout_ms": 0}]}),
        ],
    )
    def test_numeric_runtime_config_rejects_values_that_can_hang_or_spin(self, model, kwargs):
        with pytest.raises(ValidationError):
            model(**kwargs)

    @pytest.mark.parametrize(
        ("model", "field"),
        [
            (PaginationConfig, "max_pages"),
            (BrowserConfig, "timeout_ms"),
            (RetryConfig, "max_attempts"),
            (RetryConfig, "backoff_max"),
            (ValidationConfig, "min_results"),
            (ExecutionConfig, "concurrency"),
            (ExecutionConfig, "delay_between"),
            (ExecutionConfig, "domain_rate_limit"),
            (WebhookConfig, "timeout"),
        ],
    )
    @pytest.mark.parametrize("boolean", [False, True])
    def test_numeric_runtime_config_rejects_yaml_booleans(self, model, field, boolean):
        kwargs: dict[str, object] = {field: boolean}
        if model is PaginationConfig:
            kwargs["next"] = "a.next"
        if model is WebhookConfig:
            kwargs["url"] = "https://example.com/hook"

        with pytest.raises(ValidationError) as exc_info:
            model(**kwargs)

        assert exc_info.value.errors()[0]["loc"] == (field,)
        assert "must not be booleans" in str(exc_info.value)

    @pytest.mark.parametrize("boolean", [False, True])
    def test_strict_yaml_numeric_boolean_rejection_edge_cases(self, boolean):
        with pytest.raises(ValidationError) as retry_exc:
            RetryConfig(retryable_status=[500, boolean])
        assert retry_exc.value.errors()[0]["loc"] == ("retryable_status",)
        assert "must not be booleans" in str(retry_exc.value)

        class FloatControlConfig(StrictConfigModel):
            delay: float

        with pytest.raises(ValidationError) as float_exc:
            FloatControlConfig(delay=boolean)
        assert float_exc.value.errors()[0]["loc"] == ("delay",)
        assert "must not be booleans" in str(float_exc.value)

        raw = (
            f"project: test\nname: bool-control\nexecution:\n  domain_rate_limit: {str(boolean).lower()}\n"
            "target:\n  url: https://example.com\n  selectors:\n    title: h1\n"
        )
        with pytest.raises(ValidationError) as yaml_exc:
            load_config(raw)
        assert yaml_exc.value.errors()[0]["loc"] == ("execution", "domain_rate_limit")

        assert BrowserConfig(humanize=boolean).humanize is boolean

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), float("1e1000"), 0, -1])
    def test_browser_humanize_rejects_invalid_numeric_durations(self, value):
        with pytest.raises(ValidationError):
            BrowserConfig(humanize=value)

    def test_browser_humanize_accepts_positive_finite_boundary(self):
        assert BrowserConfig(humanize=MAX_BROWSER_HUMANIZE_SECONDS).humanize == MAX_BROWSER_HUMANIZE_SECONDS
        with pytest.raises(ValidationError):
            BrowserConfig(humanize=MAX_BROWSER_HUMANIZE_SECONDS + 1)

    @pytest.mark.parametrize("value", [".nan", ".inf", "-.inf", "1e1000", "0", "-1"])
    def test_loaded_yaml_rejects_invalid_browser_humanize_durations(self, value):
        raw = (
            "project: test\nname: invalid-humanize\ntarget:\n  url: https://example.com\n"
            f"  fetcher: stealthy\n  browser:\n    humanize: {value}\n  selectors:\n    title: h1\n"
        )
        with pytest.raises(ValidationError) as exc_info:
            load_config(raw)
        assert exc_info.value.errors()[0]["loc"] == ("target", "browser", "humanize")

    @pytest.mark.parametrize(
        ("model", "kwargs"),
        [
            (BrowserConfig, {"timeout_ms": MAX_BROWSER_TIMEOUT_MS + 1}),
            (BrowserConfig, {"click_timeout_ms": MAX_BROWSER_TIMEOUT_MS + 1}),
            (BrowserConfig, {"click_wait_ms": MAX_BROWSER_WAIT_MS + 1}),
            (BrowserConfig, {"wait_ms": MAX_BROWSER_WAIT_MS + 1}),
            (BrowserConfig, {"actions": [{"type": "scroll"} for _ in range(MAX_BROWSER_ACTIONS + 1)]}),
            (BrowserConfig, {"actions": [{"type": "scroll", "times": MAX_BROWSER_ACTION_REPEAT + 1}]}),
            (
                BrowserConfig,
                {
                    "actions": [
                        {
                            "type": "repeat_click",
                            "selector": "button",
                            "max_times": MAX_BROWSER_ACTION_REPEAT + 1,
                        }
                    ]
                },
            ),
            (ExecutionConfig, {"concurrency": MAX_EXECUTION_CONCURRENCY + 1}),
            (ExecutionConfig, {"delay_between": MAX_EXECUTION_DELAY_SECONDS + 1}),
            (ExecutionConfig, {"domain_rate_limit": MAX_DOMAIN_RATE_LIMIT_SECONDS + 1}),
            (PaginationConfig, {"next": "a.next", "max_pages": MAX_PAGINATION_PAGES + 1}),
            (RetryConfig, {"max_attempts": MAX_RETRY_ATTEMPTS + 1}),
            (RetryConfig, {"backoff_max": MAX_RETRY_BACKOFF_SECONDS + 1}),
            (RetryConfig, {"retryable_status": [500] * (MAX_RETRYABLE_STATUSES + 1)}),
            (WebhookConfig, {"url": "https://example.com/hook", "timeout": MAX_WEBHOOK_TIMEOUT_SECONDS + 1}),
        ],
    )
    def test_numeric_runtime_config_rejects_unbounded_resource_values(self, model, kwargs):
        with pytest.raises(ValidationError):
            model(**kwargs)

    def test_targets_and_retryable_status_reject_invalid_values(self):
        targets = [_target_dict(url=f"https://example.com/{idx}") for idx in range(MAX_TARGETS_PER_JOB + 1)]
        with pytest.raises(ValidationError):
            ScrapeConfig(**_tier1_config(target=None, targets=targets))
        with pytest.raises(ValidationError, match="valid HTTP status codes"):
            RetryConfig(retryable_status=[99, 600])
        with pytest.raises(ValidationError):
            ScrapeConfig(**_tier1_config(webhook={"url": "https://example.com/hook", "on": ["complet"]}))


# --- Transform Parser ---


_ZERO_ARGUMENT_TRANSFORMS = ("trim", "collapse_whitespace", "lowercase", "uppercase")
_ONE_ARGUMENT_TRANSFORMS = (
    "prepend",
    "append",
    "remove",
    "strip_prefix",
    "strip_suffix",
    "extract",
    "default",
)
_TWO_ARGUMENT_TRANSFORMS = ("replace", "regex")
_INVALID_TRANSFORM_ARITIES = (
    *(
        invalid
        for name in _ZERO_ARGUMENT_TRANSFORMS
        for invalid in (f"{name}:ignored", f'{name}("ignored")')
    ),
    *(
        invalid
        for name in _ONE_ARGUMENT_TRANSFORMS
        for invalid in (name, f"{name}()", f"{name}:one:two", f'{name}("one", "two")')
    ),
    *(
        invalid
        for name in _TWO_ARGUMENT_TRANSFORMS
        for invalid in (name, f"{name}:one", f'{name}("one")', f'{name}("one", "two", "three")')
    ),
)


class TestParseTransform:
    """parse_transform(), pipeline splitting, and regex/output-growth bounds."""

    @pytest.mark.parametrize(
        ("expression", "value", "expected"),
        [
            ("trim", "  hello  ", "hello"),
            ("trim()", "  hello  ", "hello"),
            ("lowercase", "HELLO", "hello"),
            ("lowercase()", "HELLO", "hello"),
            ("collapse_whitespace", "  hello \n\t world  ", "hello world"),
            ("uppercase", "hello", "HELLO"),
            ("prepend:prefix_", "value", "prefix_value"),
            ("append:_suffix", "value", "value_suffix"),
            ("replace:old:new", "old value old", "new value new"),
            ('replace("old,value", "new")', "old,value here", "new here"),
            ('replace(" ", "_")', "a b", "a_b"),
            ('append(" kg")', "10", "10 kg"),
            ('replace("x", " padded ")', "axb", "a padded b"),
            ('prepend(  "  ")', "value", "  value"),
            ('append(" , ""quoted"" ")', "value", 'value , "quoted" '),
            ("replace( old , new )", "old", "new"),
            ('replace( old , " new ")', "old value", " new  value"),
            ('replace(" old ", new )', "an old value", "annewvalue"),
            (r"regex:\d+:NUM", "item 42 and 7", "item NUM and NUM"),
            ("remove:$", "$12.99", "12.99"),
            ("strip_prefix:SKU-", "SKU-123", "123"),
            ("strip_suffix: USD", "12.99 USD", "12.99"),
            (r"extract:(\d+\.\d+)", "price: 12.99 USD", "12.99"),
            ("default:unknown", "   ", "unknown"),
            ("default:unknown", "present", "present"),
        ],
    )
    def test_builtin_transforms(self, expression, value, expected):
        assert parse_transform(expression)(value) == expected

    @pytest.mark.parametrize(
        ("replacement", "result"),
        [
            (r"<\1>", "item <42>"),
            (r"<\g<n>>", "item <42>"),
            (r"\g<0>-\1", "item 42-42"),
            # The pattern has one group; these failed only on a page that matched.
            (r"\2", None),
            (r"\g<cents>", None),
            (r"\y", None),
        ],
    )
    def test_regex_replacement_names_only_groups_the_pattern_has(self, replacement, result):
        expression = f'regex("(?P<n>\\d+)", "{replacement}")'
        if result is None:
            with pytest.raises(ValueError, match="Invalid regex replacement"):
                parse_transform(expression)
        else:
            assert parse_transform(expression)("item 42") == result

    @pytest.mark.parametrize(
        ("pipeline", "value", "expected"),
        [
            ('regex("a|b", "X")|append("|done")', "a b", "X X|done"),
            ("extract:[|]|append:(", "before|after", "|("),
            ("regex:a:[|trim", " a ", "["),
        ],
    )
    def test_pipeline_parser_handles_pipes_and_brackets(self, pipeline, value, expected):
        assert apply_transforms(value, parse_transform_pipeline(pipeline)) == expected

    @pytest.mark.parametrize(
        "step",
        [
            'append("a""|""b")',
            r"extract:(a\)|b)",
            "extract:[a:|]",
            r"regex:a\::[",
            r"append:\(",
            'append  ("a|b")',
        ],
    )
    def test_pipeline_splitter_preserves_step_boundaries(self, step):
        assert split_transform_pipeline(f" trim | \t{step} | lowercase ") == [
            "trim",
            step,
            "lowercase",
        ]

    @pytest.mark.parametrize(
        "step",
        [
            'append("' + "x" * 10_000 + '")',
            "append:" + "(" * 10_000,
            "extract:" + "[x|]" * 2_500,
            "regex:" + "[x|]" * 2_500 + ":[",
        ],
        ids=["quoted-argument", "literal-parentheses", "extract-pattern", "regex-pattern"],
    )
    def test_pipeline_splitter_copies_only_linear_string_volume(self, step):
        class TrackedString(str):
            copied_characters = 0

            def __getitem__(self, key):
                value = super().__getitem__(key)
                if isinstance(key, slice):
                    self.copied_characters += len(value)
                return value

        raw = TrackedString(f" trim | {step} | lowercase ")
        assert split_transform_pipeline(raw) == ["trim", step, "lowercase"]
        assert raw.copied_characters <= 2 * len(raw)

    @pytest.mark.parametrize(
        "pipeline",
        [
            'append("unterminated)|trim',
            "extract:(a|b",
            "extract:[a|b",
            "trim|",
            "trim||lowercase",
        ],
    )
    def test_pipeline_parser_rejects_malformed_or_blank_steps(self, pipeline):
        with pytest.raises(ValueError):
            parse_transform_pipeline(pipeline)

    def test_regex_rejects_oversized_patterns(self, monkeypatch):
        monkeypatch.setattr(
            "scrapeyard.config.transforms.get_settings",
            lambda: SimpleNamespace(
                transform_regex_max_pattern_bytes=4,
                transform_regex_timeout_seconds=0.1,
            ),
        )
        with pytest.raises(ValueError, match="exceeds 4 UTF-8 bytes"):
            parse_transform("regex:12345:x")

    @pytest.mark.parametrize(
        "pattern",
        [
            "(?:a{100}){200}",
            "a{5001}a{5001}",
            "(?x)(?:a {100}){200} # [",
            "(?#[)(?:a{100}){200}(?#])",
            r"(?fi)(?:[\x00-\U0010FFFF]{98}){99}",
            r"(?V1i)(?:[\x00-\U0010FFFF]{98}){99}",
            "(?x)(?:a{100 }){200 }",
            "#(?x)(?:a{100}){200}",
            r"(?fi)(?:[ab\p{L}]{90}){100}",
        ],
    )
    def test_regex_refuses_counted_repeats_that_compile_large(self, pattern):
        with pytest.raises(ValueError, match="repeats too much"):
            parse_transform(f'extract("{pattern}")')

    @pytest.mark.parametrize(
        "pattern",
        [r"\$?(\d+(?:\.\d{2})?)", "[a-f0-9]{64}", r"(?:\d{1,3}\.){3}\d{1,3}", "(?:a{0,1000}){9}"],
    )
    def test_regex_accepts_ordinary_counted_repeats(self, pattern):
        parse_transform(f'extract("{pattern}")')

    def test_regex_nested_too_deeply_is_invalid_not_an_error(self):
        with pytest.raises(ValueError, match="nested too deeply"):
            parse_transform(f'extract("{"(" * 400}a{")" * 400}")')

    @pytest.mark.parametrize(("selectors", "accepted"), [(10, True), (11, False)])
    def test_one_configs_regex_patterns_share_one_budget(self, selectors, accepted):
        lines = "\n".join(
            f'    f{index}:\n      query: h1\n      transform: extract("(?:a{{90}}){{100}}")'
            for index in range(selectors)
        )
        yaml_text = (
            "project: regex-budget\nname: shared\ntarget:\n  url: https://example.com\n"
            f"  selectors:\n{lines}\n"
        )
        if accepted:
            load_config(yaml_text)
        else:
            with pytest.raises(ValueError, match="repeat too much together"):
                load_config(yaml_text)

    def test_regex_times_out_catastrophic_backtracking(self, monkeypatch):
        monkeypatch.setattr(
            "scrapeyard.config.transforms.get_settings",
            lambda: SimpleNamespace(
                transform_regex_max_pattern_bytes=2048,
                transform_regex_timeout_seconds=0.001,
            ),
        )
        fn = parse_transform("regex:(a|aa)+$:x")
        with pytest.raises(ValueError, match="timed out"):
            fn("a" * 20_000 + "!")

    def test_regex_replacement_rejects_predicted_output_growth(self, monkeypatch):
        monkeypatch.setattr(
            "scrapeyard.config.transforms.get_settings",
            lambda: SimpleNamespace(
                transform_regex_max_pattern_bytes=2048,
                transform_regex_timeout_seconds=0.1,
                transform_max_value_bytes=1024,
            ),
        )
        fn = parse_transform("regex:a:" + ("x" * 300))
        with pytest.raises(ValueError, match="exceeds 1024 UTF-8 bytes"):
            fn("aaaa")

    @pytest.mark.parametrize("expression", ['extract("(a)?b")', "extract:(a)?b"])
    @pytest.mark.parametrize(("value", "expected"), [("ab", "a"), ("b", ""), ("c", "")])
    def test_extract_optional_capture_group(self, expression, value, expected):
        assert parse_transform(expression)(value) == expected
        transforms = parse_transform_pipeline(f'{expression}|default("missing")')
        assert apply_transforms(value, transforms) == (expected or "missing")

    @pytest.mark.parametrize(
        ("expression", "match"),
        [
            ('prepend("unterminated)', "Invalid transform arguments"),
            ("join:,", "list-level operation"),
            ('join(",")', "list-level operation"),
            ("bogus", "Unknown transform"),
        ],
    )
    def test_invalid_transform_syntax_or_name_raises(self, expression, match):
        with pytest.raises(ValueError, match=match):
            parse_transform(expression)

    @pytest.mark.parametrize("raw", _INVALID_TRANSFORM_ARITIES)
    def test_rejects_incorrect_argument_count(self, raw):
        with pytest.raises(ValueError, match=r"requires exactly \d+ arguments?.*received"):
            parse_transform(raw)


class TestApplyTransforms:
    """apply_transforms() chaining and output-growth bounds."""

    def test_chains_multiple_transforms_and_handles_empty(self):
        transforms = [
            parse_transform("trim"),
            parse_transform("lowercase"),
            parse_transform("append:!"),
        ]
        assert apply_transforms("  HELLO  ", transforms) == "hello!"
        assert apply_transforms("value", []) == "value"

    def test_literal_replacement_stops_exponential_growth_before_allocation(self, monkeypatch):
        monkeypatch.setattr(
            "scrapeyard.config.transforms.get_settings",
            lambda: SimpleNamespace(transform_max_value_bytes=1024),
        )
        transforms = [parse_transform("replace:a:aa") for _ in range(11)]
        with pytest.raises(ValueError, match=r"exceeds 1024 UTF-8 bytes \(predicted 2048\)"):
            apply_transforms("a", transforms)

    def test_initial_multibyte_value_is_bounded_by_utf8_bytes(self, monkeypatch):
        monkeypatch.setattr(
            "scrapeyard.config.transforms.get_settings",
            lambda: SimpleNamespace(transform_max_value_bytes=1024),
        )
        with pytest.raises(ValueError, match="exceeds 1024 UTF-8 bytes"):
            apply_transforms("é" * 513, [])

    def test_config_rejects_excessive_transform_pipeline_steps(self, monkeypatch):
        monkeypatch.setattr(
            "scrapeyard.config.transforms.get_settings",
            lambda: SimpleNamespace(
                transform_max_pipeline_steps=2,
                transform_regex_max_pattern_bytes=2048,
                transform_regex_timeout_seconds=0.1,
            ),
        )
        with pytest.raises(ValidationError, match="pipeline exceeds 2 steps"):
            ScrapeConfig(
                **_tier1_config(
                    target=_target_dict(
                        selectors={"title": {"query": "h1", "transform": "trim|lowercase|uppercase"}}
                    )
                )
            )


# --- YAML Loader ---


def _nested_mapping(collection_depth: int) -> str:
    lines = [f"{'  ' * depth}level_{depth}:" for depth in range(collection_depth)]
    lines.append(f"{'  ' * collection_depth}value: leaf")
    return "\n".join(lines)


class TestLoadConfig:
    """load_config() YAML security, surrogate, and example-config validation."""

    def test_tier1_and_tier2_yaml(self):
        tier1 = load_config(
            "project: demo\nname: job1\ntarget:\n  url: https://example.com\n  selectors:\n    title: h1\n"
        )
        assert tier1.project == "demo" and tier1.target is not None
        assert tier1.target.url == "https://example.com"

        tier2 = load_config(
            "project: demo\nname: job2\ntargets:\n"
            "  - url: https://example.com\n    selectors:\n      title: h1\n"
            "  - url: https://example.org\n    selectors:\n      heading: h2\n"
        )
        assert tier2.targets is not None and len(tier2.targets) == 2
        assert tier2.targets[1].url == "https://example.org"

    def test_rejects_yaml_aliases_duplicates_unhashable_and_non_mapping_roots(self):
        with pytest.raises(yaml.YAMLError, match="aliases"):
            load_config(
                "project: demo\nname: alias-job\nselectors: &s\n  title: h1\n"
                "target:\n  url: https://example.com\n  selectors: *s\n"
            )
        with pytest.raises(yaml.YAMLError, match="Duplicate YAML key"):
            load_config(
                "project: demo\nproject: other\nname: dup\n"
                "target:\n  url: https://example.com\n  selectors:\n    title: h1\n"
            )
        with pytest.raises(yaml.YAMLError) as secret_dup:
            load_config("secret-token: first\nsecret-token: second\n")
        assert "secret-token" not in str(secret_dup.value)
        with pytest.raises(yaml.YAMLError, match="mapping keys must be hashable"):
            load_config("? [project]\n: demo\n")
        with pytest.raises(ValueError, match="root must be a mapping"):
            load_config("- just\n- a\n- list")

    def test_yaml_loader_collection_nesting_boundary(self):
        parsed = load_yaml_mapping(_nested_mapping(MAX_YAML_NESTING - 1))
        assert "level_0" in parsed
        with pytest.raises(
            yaml.YAMLError,
            match=rf"YAML nesting exceeds {MAX_YAML_NESTING} levels",
        ) as exc_info:
            load_yaml_mapping(_nested_mapping(MAX_YAML_NESTING))
        assert not isinstance(exc_info.value, RecursionError)

    def test_yaml_1_2_keys_and_booleans(self):
        config = load_config(
            """
project: demo
name: yaml12
adaptive: true
schedule:
  cron: "0 * * * *"
  enabled: false
webhook:
  url: https://example.com/hook
  on: [complete, failed]
target:
  url: https://example.com
  selectors:
    title: h1
"""
        )
        assert config.adaptive is True
        assert config.schedule is not None and config.schedule.enabled is False
        assert config.webhook is not None
        assert [status.value for status in config.webhook.on] == ["complete", "failed"]

    @pytest.mark.parametrize(
        ("selectors", "url", "location"),
        [
            ('"\\ud800": h1', "https://example.com", r"target.selectors.\ud800"),
            ('"\\ud83d\\ude00": h1', "https://example.com", r"target.selectors.\ud83d\ude00"),
            ('title: "h1\\U0000DC80"', "https://example.com", "target.selectors.title"),
            (
                'title: {query: h1, transform: "append(\\"\\udfff\\")"}',
                "https://example.com",
                "target.selectors.title.transform",
            ),
            ("title: h1", '"https://example.com/\\ud800"', "target.url"),
        ],
        ids=["field-name", "escaped-pair", "selector", "transform-argument", "url"],
    )
    def test_surrogate_code_points_are_rejected_with_an_encodable_location(
        self, selectors, url, location
    ):
        yaml_str = f"project: demo\nname: job\ntarget:\n  url: {url}\n  selectors:\n    {selectors}\n"
        with pytest.raises(ValueError) as caught:
            load_config(yaml_str)
        message = str(caught.value)
        assert message == (
            "Config strings must not contain surrogate code points (U+D800 to U+DFFF): "
            f"{location}"
        )
        message.encode("utf-8")

    def test_surrogates_are_rejected_in_list_items_and_secret_bearing_configs(self, monkeypatch):
        monkeypatch.setenv(
            "SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST", '{"demo":["SCRAPEYARD_SECRET_TOKEN"]}'
        )
        monkeypatch.setenv("SCRAPEYARD_SECRET_TOKEN", "token-value-1")
        get_settings.cache_clear()
        yaml_str = """
project: demo
name: job
targets:
  - url: https://example.com/${SCRAPEYARD_SECRET_TOKEN}
    selectors:
      title: h1
  - url: https://example.org
    selectors:
      title: h1
    browser:
      extra_headers:
        X-Note: "\\ud800"
"""
        with pytest.raises(ValueError, match=r"targets\.1\.browser\.extra_headers\.X-Note$"):
            load_config(yaml_str)

    @pytest.mark.parametrize(
        "rel_path",
        [
            "template.yaml",
            *(
                str(path.relative_to(_REPO_ROOT))
                for path in sorted((_REPO_ROOT / "examples").glob("*.yaml"))
            ),
        ],
    )
    def test_shipped_template_and_example_configs_load(self, rel_path: str):
        config = load_config((_REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        assert config.resolved_targets()


# --- Proxy & Detection Bounds ---


class TestProxyAndDetectionBounds:
    """Proxy SSRF/URL validation and detection/validation collection bounds."""

    def test_proxy_direct_and_trimming(self):
        direct = ScrapeConfig(**_tier1_config(target=_target_dict(proxy={"url": "direct"})))
        assert direct.target is not None and direct.target.proxy is not None
        assert direct.target.proxy.url == "direct"

        trimmed = ScrapeConfig(**_tier1_config(proxy={"url": " http://gate.example.com:7777 "}))
        assert trimmed.proxy is not None and trimmed.proxy.url == "http://gate.example.com:7777"

    @pytest.mark.parametrize(
        ("proxy_url", "match"),
        [
            ("proxy.example.com:8080", None),
            ("file:///tmp/proxy.sock", None),
            ("http:///missing-host", None),
            ("http://gate.example.com:bad", None),
            ("http://127.0.0.1:8080", "non-public"),
        ],
    )
    def test_invalid_or_non_public_proxy_url_raises(self, proxy_url, match):
        with pytest.raises(ValidationError, match=match):
            ScrapeConfig(**_tier1_config(proxy={"url": proxy_url}))

    @pytest.mark.parametrize("field", ["text_patterns", "css_selectors"])
    @pytest.mark.parametrize("value", ["", "   "])
    def test_detection_patterns_reject_blank_values(self, field, value):
        with pytest.raises(ValidationError, match="must not be blank"):
            MapDetectionConfig(**{field: [value]})
        with pytest.raises(ValidationError, match="must not be blank"):
            StockPatternConfig(**{field: [value]})

    def test_map_detection_preserves_explicit_empty_price_value_and_normalizes_text(self):
        assert MapDetectionConfig(price_value_patterns=[""]).price_value_patterns == [""]
        assert MapDetectionConfig(text_patterns=["  CALL FOR PRICE  "]).text_patterns == [
            "call for price"
        ]

    @pytest.mark.parametrize(
        ("model", "field", "values"),
        [
            (MapDetectionConfig, "text_patterns", ["Call For Price", "call for price"]),
            (MapDetectionConfig, "css_selectors", [".price", ".price"]),
            (MapDetectionConfig, "price_value_patterns", ["hidden", "hidden"]),
            (StockPatternConfig, "text_patterns", ["In Stock", "in stock"]),
        ],
    )
    def test_detection_patterns_reject_semantic_duplicates(self, model, field, values):
        with pytest.raises(ValidationError, match="must be unique"):
            model(**{field: values})

    @pytest.mark.parametrize(
        ("field", "limit"),
        [
            ("text_patterns", MAX_DETECTION_PATTERNS),
            ("css_selectors", MAX_DETECTION_CSS_SELECTORS),
            ("price_value_patterns", MAX_DETECTION_PATTERNS),
        ],
    )
    def test_rejects_detection_collections_over_limit(self, field, limit):
        values = [f"pattern-{index}" for index in range(limit + 1)]
        with pytest.raises(ValidationError, match="too_long|at most"):
            MapDetectionConfig(**{field: values})

    def test_rejects_detection_pattern_over_item_limit(self):
        with pytest.raises(ValidationError, match="must not exceed"):
            MapDetectionConfig(text_patterns=["x" * (MAX_DETECTION_TEXT_PATTERN_CHARS + 1)])

    def test_required_fields_bounds_and_uniqueness(self):
        with pytest.raises(ValidationError, match="must not be blank"):
            ValidationConfig(required_fields=[" "])
        with pytest.raises(ValidationError, match="must be unique"):
            ValidationConfig(required_fields=["price", "price"])
        with pytest.raises(ValidationError, match="too_long|at most"):
            ValidationConfig(
                required_fields=[f"field-{index}" for index in range(MAX_REQUIRED_FIELDS + 1)]
            )
