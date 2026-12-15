from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(".github/workflows")


def _workflow(name: str) -> dict[str, Any]:
    # BaseLoader keeps GitHub's `on` key as a string instead of applying
    # YAML 1.1's obsolete boolean conversion.
    loaded = yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(loaded, dict)
    return loaded


def _run_commands(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_ci_required_gate_contracts() -> None:
    workflow = _workflow("ci.yml")
    assert set(workflow["on"]) == {"pull_request", "push", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] == "true"

    quality = workflow["jobs"]["quality"]
    assert quality["strategy"]["matrix"]["python-version"] == ["3.12", "3.14"]
    quality_commands = _run_commands(quality)
    for command in (
        "poetry check --lock",
        "poetry sync --no-interaction",
        "python scripts/check_packaging_toolchain.py",
        "poetry run ruff check src tests scripts security",
        "poetry run mypy src",
        "poetry run pytest",
    ):
        assert command in quality_commands

    build_commands = _run_commands(workflow["jobs"]["build"])
    assert "python scripts/check_packaging_toolchain.py" in build_commands
    assert "poetry build" in build_commands
    assert "python scripts/inspect_distribution.py dist" in build_commands
    assert "python scripts/smoke_install_distribution.py dist" in build_commands
    assert build_commands.count("audit_dependencies.py export-production") == 2
    assert 'cmp "${export_dir}/first.txt" "${export_dir}/second.txt"' in build_commands

    live_redis = workflow["jobs"]["live-redis"]
    assert live_redis["services"]["redis"]["image"] == (
        "redis:7.4.12-bookworm@sha256:"
        "6b645a37f49b0546582468706b32e71a8b7fbb5ba4583d0f9e27a8004716b738"
    )
    assert live_redis["env"]["SCRAPEYARD_API_CREDENTIALS"]
    assert live_redis["env"]["SCRAPEYARD_REDIS_DSN"].endswith("/15")
    assert live_redis["env"]["SCRAPEYARD_LIVE_REDIS_REQUIRED"] == "1"
    live_commands = _run_commands(live_redis)
    assert "python scripts/check_packaging_toolchain.py" in live_commands
    assert "pytest -W error --no-cov -m live_redis tests/live_redis" in live_commands
    # tests/live_redis asserts appendonly, which a service container can't be
    # started with, so it is set before the tests run.
    step_names = [step.get("name", "") for step in live_redis["steps"]]
    persistence = step_names.index("Enable Redis append-only persistence")
    assert persistence < step_names.index("Exercise the authenticated real Redis/arq path")
    assert (
        'docker exec "${{ job.services.redis.id }}" redis-cli CONFIG SET appendonly yes'
        in live_redis["steps"][persistence]["run"]
    )


def test_ci_lets_the_real_browser_tests_start_a_sandboxed_chromium() -> None:
    quality = _workflow("ci.yml")["jobs"]["quality"]
    install = next(
        step for step in quality["steps"] if step.get("name", "").startswith("Install Chromium")
    )
    assert install["if"] == "matrix.python-version == '3.14'"
    assert "playwright install --with-deps --no-shell chromium" in install["run"]
    # Scrapeyard never starts Chromium with --no-sandbox, so the runner has to
    # allow the user namespaces the sandbox is built from.
    assert "sysctl -w kernel.apparmor_restrict_unprivileged_userns=0" in install["run"]


def test_ci_lints_and_type_checks_once_against_the_configured_target() -> None:
    quality = _workflow("ci.yml")["jobs"]["quality"]
    lint = next(step for step in quality["steps"] if step.get("name") == "Lint")
    type_check = next(step for step in quality["steps"] if step.get("name") == "Type check")
    # ruff and mypy check against the target version in pyproject.toml regardless of interpreter.
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert 'python_version = "3.12"' in pyproject
    assert lint["if"] == "matrix.python-version == '3.12'"
    assert lint["run"] == "poetry run ruff check src tests scripts security"
    assert type_check["if"] == "matrix.python-version == '3.12'"
    assert type_check["run"] == "poetry run mypy src"


def test_ci_caches_only_dependency_downloads_without_build_key_poisoning() -> None:
    for filename in ("ci.yml", "dependency-audit.yml"):
        workflow = _workflow(filename)
        cache_steps = [
            step
            for job in workflow["jobs"].values()
            for step in job["steps"]
            if step.get("uses", "").startswith("actions/cache@")
        ]
        assert cache_steps
        for step in cache_steps:
            assert set(step["with"]["path"].splitlines()) == {
                "~/.cache/pip",
                "~/.cache/pypoetry/artifacts",
            }

    ci = _workflow("ci.yml")
    build_cache = next(
        step
        for step in ci["jobs"]["build"]["steps"]
        if step.get("uses", "").startswith("actions/cache@")
    )
    live_cache = next(
        step
        for step in ci["jobs"]["live-redis"]["steps"]
        if step.get("uses", "").startswith("actions/cache@")
    )
    # The build job installs only Poetry (never `poetry sync`), so it must not
    # write to the full-environment cache key shared by quality and live-redis.
    assert build_cache["with"]["key"] != live_cache["with"]["key"]
    assert "ci-env-" in live_cache["with"]["key"]
    assert "ci-build-" in build_cache["with"]["key"]


def test_dependency_audit_remains_scheduled_and_required() -> None:
    workflow = _workflow("dependency-audit.yml")
    assert set(workflow["on"]) == {
        "pull_request",
        "push",
        "schedule",
        "workflow_dispatch",
    }
    assert workflow["on"]["schedule"] == [{"cron": "23 9 * * 1"}]
    assert workflow["permissions"] == {"contents": "read"}
    assert "github.event_name" in workflow["concurrency"]["group"]
    assert workflow["jobs"]["dependency-audit"]["strategy"]["matrix"][
        "python-version"
    ] == ["3.12", "3.14"]

    commands = _run_commands(workflow["jobs"]["dependency-audit"])
    assert "python scripts/check_packaging_toolchain.py" in commands
    assert "python -m pip_audit --local --progress-spinner=off" in commands
    assert "poetry run python scripts/audit_dependencies.py all" in commands
    # Packages virtualenv preinstalls are audited too, so Poetry's seeded pip
    # gets the pinned one.
    assert commands.index("poetry run python -m pip install --upgrade pip==") < commands.index(
        "audit_dependencies.py all"
    )


def test_container_verification_builds_once_fans_out_and_isolates_caches() -> None:
    workflow = _workflow("container-verification.yml")
    assert set(workflow["on"]) == {
        "pull_request",
        "push",
        "schedule",
        "workflow_dispatch",
    }
    assert workflow["on"]["schedule"] == [
        {"cron": "41 8 * * 1"},
        {"cron": "41 7 * * 6"},
    ]
    assert workflow["permissions"] == {"contents": "read"}

    jobs = workflow["jobs"]
    assert {"build", "security", "browser-smoke", "quick-qualification", "full-load-soak"} <= set(
        jobs
    )

    # Single build-once job writes PR cache only to pr-<N>, never to main.
    build_commands = _run_commands(jobs["build"])
    assert 'cache_to=type=gha,mode=max,scope=pr-${PR_NUMBER}' in build_commands
    assert 'if [ "$GITHUB_REF" = "refs/heads/main" ]' in build_commands

    # Fan-out jobs depend on build and never export cache writes on PRs.
    for fanout_name in ("security", "browser-smoke", "quick-qualification"):
        assert jobs[fanout_name]["needs"] == "build"

    security = jobs["security"]
    security_commands = _run_commands(security)
    assert "docker build --pull --no-cache --tag scrapeyard:security-scan ." in security_commands
    assert (
        'run_container_security_scan.sh scrapeyard:security-scan "${dependencies[@]}"'
        in security_commands
    )
    assert "config --images redis egress-probe" in security_commands
    artifact = next(
        step
        for step in security["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert artifact["if"] == "always()"

    smoke = jobs["browser-smoke"]
    smoke_commands = _run_commands(smoke)
    assert "install_container_runtime.sh" in smoke_commands
    assert "run_container_browser_smoke.sh --no-build" in smoke_commands
    assert "run_container_browser_smoke.sh --no-cache" in smoke_commands
    for step in smoke["steps"]:
        if step.get("uses", "").startswith("docker/build-push-action@"):
            assert "cache-to" not in step.get("with", {})

    quick = jobs["quick-qualification"]
    quick_commands = _run_commands(quick)
    assert "run_release_qualification.sh --profile quick --no-build" in quick_commands
    assert "run_release_qualification.sh --profile quick --no-cache" in quick_commands
    for step in quick["steps"]:
        if step.get("uses", "").startswith("docker/build-push-action@"):
            assert "cache-to" not in step.get("with", {})

    full = jobs["full-load-soak"]
    assert "run_release_qualification.sh --profile full --no-cache" in _run_commands(full)


def test_release_rehearsal_preserves_deploy_contract_and_cache_isolation() -> None:
    workflow = _workflow("release-rehearsal.yml")
    assert set(workflow["on"]) == {"pull_request", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["on"]["workflow_dispatch"]["inputs"]["use_build_cache"]["default"] == "false"

    jobs = workflow["jobs"]
    assert set(jobs) == {"revisions", "previous-release", "candidate-release", "release-rehearsal"}
    assert jobs["revisions"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["previous-release"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["release-rehearsal"]["permissions"] == {"contents": "read", "actions": "read"}
    assert "permissions" not in jobs["candidate-release"]

    # Neither release builder writes to any shared BuildKit cache scope.
    for role_job in (jobs["previous-release"], jobs["candidate-release"]):
        for step in role_job["steps"]:
            if step.get("uses", "").startswith("docker/build-push-action@"):
                assert "cache-to" not in step.get("with", {})

    # Previous release reuses verified main artifacts and falls back to create().
    prev_commands = _run_commands(jobs["previous-release"])
    assert "resolve_reusable_release.py fetch" in prev_commands
    assert "scripts/release_artifact.py" in prev_commands

    # Exact deploy_production.sh artifact contract preserved on release-rehearsal.
    rehearsal = jobs["release-rehearsal"]
    rehearsal_commands = _run_commands(rehearsal)
    assert "run_deployment_rehearsal.sh --boot-service" in rehearsal_commands
    assert "release_artifact.py verify --scanned" in rehearsal_commands
    ship_upload = next(
        step
        for step in rehearsal["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and step["with"]["name"] == "scrapeyard-release-${{ env.CANDIDATE }}"
    )
    assert ship_upload["if"] == "github.event_name == 'workflow_dispatch'"


def test_all_third_party_actions_are_pinned_to_full_commit_shas() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        workflow = _workflow(path.name)
        for job in workflow["jobs"].values():
            for step in job["steps"]:
                uses = step.get("uses", "")
                if uses and not uses.startswith("./"):
                    assert re.fullmatch(r"[a-z0-9-]+/[a-z0-9-]+(/[a-z0-9-]+)*@[0-9a-f]{40}", uses), (
                        path,
                        uses,
                    )
