"""Contracts for the production Compose settings surface."""

from __future__ import annotations

from pathlib import Path

import yaml

from scrapeyard.common.settings import ServiceSettings

_QUALIFICATION_ONLY_SETTINGS = frozenset(
    {
        "SCRAPEYARD_QUALIFICATION_MODE",
        "SCRAPEYARD_QUALIFICATION_CRASH_POINT",
        "SCRAPEYARD_QUALIFICATION_MARKER_DIR",
    }
)


def _production_environment_source() -> dict[str, str]:
    compose = yaml.load(
        Path("docker-compose.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    return compose["services"]["scrapeyard"]["environment"]


def test_production_compose_enumerates_every_runtime_setting() -> None:
    environment = _production_environment_source()
    model_settings = {
        f"SCRAPEYARD_{name.upper()}" for name in ServiceSettings.model_fields
    }

    assert set(environment) == model_settings - _QUALIFICATION_ONLY_SETTINGS
    assert _QUALIFICATION_ONLY_SETTINGS.isdisjoint(environment)
    assert all(
        expression.startswith(f"${{{name}:")
        for name, expression in environment.items()
    )
    assert environment["SCRAPEYARD_UNTRUSTED_SUBMISSIONS"] == "${SCRAPEYARD_UNTRUSTED_SUBMISSIONS:-true}"
    assert environment["SCRAPEYARD_EGRESS_POLICY_PROBE_HOST"] == "${SCRAPEYARD_EGRESS_POLICY_PROBE_HOST:-172.30.0.248}"
    assert environment["SCRAPEYARD_EGRESS_POLICY_PROBE_PORT"] == "${SCRAPEYARD_EGRESS_POLICY_PROBE_PORT:-8080}"
    assert (
        environment["SCRAPEYARD_EGRESS_POLICY_PROBE_LIVENESS_PORT"]
        == "${SCRAPEYARD_EGRESS_POLICY_PROBE_LIVENESS_PORT:-8081}"
    )


def test_trusted_compose_overlays_explicitly_disable_production_attestation() -> None:
    for path in ("docker-compose.local.yml", "docker-compose.qualification.yml"):
        compose = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        environment = compose["services"]["scrapeyard"]["environment"]
        assert environment["SCRAPEYARD_UNTRUSTED_SUBMISSIONS"] == "false"
        assert environment["SCRAPEYARD_EGRESS_POLICY_PROBE_HOST"] == ""
        assert environment["SCRAPEYARD_EGRESS_POLICY_PROBE_PORT"] == "0"
        assert environment["SCRAPEYARD_EGRESS_POLICY_PROBE_LIVENESS_PORT"] == "0"


def test_scrapeyard_service_runs_under_an_init_in_every_compose_file() -> None:
    # Browser runs leave orphaned Chromium children that only PID 1 can reap;
    # under Uvicorn as PID 1 they stay as zombies until pids_limit is exhausted.
    base = yaml.load(Path("docker-compose.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert base["services"]["scrapeyard"]["init"] == "true"
    for path in (
        "docker-compose.local.yml",
        "docker-compose.qualification.yml",
        "docker-compose.smoke.yml",
    ):
        overlay = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        assert overlay["services"]["scrapeyard"].get("init", "true") == "true"
