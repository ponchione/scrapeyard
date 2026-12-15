from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.rehearsal import probe_health, verify_deployment
from tests.rehearsal.verify_deployment import KNOWN_CONFIG, PROJECT, RehearsalFailure

RUNNER = Path("scripts/run_deployment_rehearsal.sh")
CLIENT_KEY = "client-secret"
MONITOR_KEY = "monitor-secret"
SECRET_VALUE = "http://rehearsal:0123456789abcdef@203.66.81.250:3128"


class _FakeDeployment(ThreadingHTTPServer):
    """The parts of the API the rehearsal reads, with one switchable fault."""

    def __init__(self, fault: str | None = None) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.fault = fault
        self.runs: dict[str, str] = {}
        self.result_status = "failed"
        self.ready_polls = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    server: _FakeDeployment

    def log_message(self, *_args: Any) -> None:
        pass

    def _send(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _caller(self) -> str | None:
        return {CLIENT_KEY: "client", MONITOR_KEY: "monitor"}.get(
            self.headers.get("X-API-Key", "")
        )

    def do_GET(self) -> None:
        fault, caller, path = self.server.fault, self._caller(), self.path.split("?")[0]
        if path == "/health":
            return self._send(200, {"status": "ok"})
        if path == "/health/ready":
            if caller is None and fault != "readiness_is_public":
                return self._send(401, {"error": "unauthenticated"})
            if caller == "client" and fault != "client_reads_readiness":
                return self._send(403, {"error": "forbidden"})
            self.server.ready_polls += 1
            if fault == "never_ready" or self.server.ready_polls < 2:
                return self._send(503, {"status": "unhealthy"})
            return self._send(200, {"status": "ok", "workers": {"active_tasks": 0}})
        if caller != "client":
            return self._send(401, {"error": "unauthenticated"})
        parts = path.strip("/").split("/")
        if parts[0] == "jobs" and len(parts) == 2:
            config = verify_deployment.secret_reference_config(verify_deployment.SECRET_NAME)
            if fault == "secret_leaks":
                config = config.replace("${" + verify_deployment.SECRET_NAME + "}", SECRET_VALUE)
            return self._send(200, {"job_id": parts[1], "config_yaml": config})
        if parts[0] == "jobs" and len(parts) == 4:
            status = "queued" if fault == "never_runs" else "failed"
            return self._send(200, {"job_id": parts[1], "run_id": parts[3], "status": status})
        if parts[0] == "results":
            run_id = self.server.runs.get(IDEMPOTENCY_KEY)
            leaked = {"secret_leaks": SECRET_VALUE, "password_leaks": "Proxy password 0123456789abcdef"}
            return self._send(
                200,
                {
                    **({"leaked": leaked[fault]} if fault in leaked else {}),
                    "job_id": parts[1],
                    "run_id": run_id,
                    "status": self.server.result_status,
                    "project": PROJECT,
                    "name": "known-run",
                    "config_hash": "0" * 64,
                    "completed_at": "2026-10-10T00:00:00Z",
                    "added_by_a_later_release": True,
                },
            )
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self._caller() != "client":
            return self._send(403 if self._caller() else 401, {"error": "forbidden"})
        assert self.headers["Content-Type"] == "application/x-yaml"
        missing = verify_deployment.secret_reference_config(verify_deployment.MISSING_SECRET_NAME)
        defined = verify_deployment.secret_reference_config(verify_deployment.SECRET_NAME)
        assert body in {KNOWN_CONFIG.encode(), missing.encode(), defined.encode()}
        unresolved = {missing.encode(): verify_deployment.MISSING_SECRET_NAME}
        if self.server.fault == "secret_unresolved":
            unresolved[defined.encode()] = verify_deployment.SECRET_NAME
        if body in unresolved and self.server.fault != "missing_secret_accepted":
            return self._send(
                422, {"error": f"Invalid config: Missing deployment secret reference {unresolved[body]}"}
            )
        key = self.headers["Idempotency-Key"]
        replayed = key in self.server.runs and self.server.fault != "replay_starts_a_run"
        if not replayed:
            self.server.runs[key] = f"run-{len(self.server.runs)}-{os.urandom(2).hex()}"
        self._send(
            202,
            {"job_id": "job-1", "run_id": self.server.runs[key], "status": "queued"},
            {"Idempotency-Replayed": "true"} if replayed else None,
        )


IDEMPOTENCY_KEY = verify_deployment.IDEMPOTENCY_KEY


@pytest.fixture
def deployment(request: pytest.FixtureRequest):
    server = _FakeDeployment(getattr(request, "param", None))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_verifier_records_a_known_run_and_finds_it_unchanged(deployment, tmp_path, monkeypatch):
    monkeypatch.setattr(verify_deployment.time, "sleep", lambda _seconds: None)
    known_path = tmp_path / "known.json"
    known = verify_deployment.record(deployment.url, CLIENT_KEY, known_path, timeout=5)
    # Only the fields Eyebox depends on are kept, so a newer release may add more.
    assert set(known) == set(verify_deployment.KNOWN_FIELDS)
    assert json.loads(known_path.read_text()) == known
    report = verify_deployment.check(deployment.url, CLIENT_KEY, MONITOR_KEY, known_path)
    assert report["known_run"] == known
    assert report["readiness"] == "ok"
    assert len(deployment.runs) == 1

    deployment.result_status = "complete"
    with pytest.raises(RehearsalFailure, match="known run changed"):
        verify_deployment.check(deployment.url, CLIENT_KEY, MONITOR_KEY, known_path)


def test_verifier_runs_new_work_under_a_key_never_used_before(deployment, tmp_path, monkeypatch):
    monkeypatch.setattr(verify_deployment.time, "sleep", lambda _seconds: None)
    known = verify_deployment.record(deployment.url, CLIENT_KEY, tmp_path / "known.json", timeout=5)

    run = verify_deployment.run_new(deployment.url, CLIENT_KEY, timeout=5)

    assert run["status"] == "failed"
    assert run["run_id"] != known["run_id"]
    assert len(deployment.runs) == 2


def test_verifier_runs_a_job_that_names_a_deployment_secret(deployment, monkeypatch):
    monkeypatch.setattr(verify_deployment.time, "sleep", lambda _seconds: None)

    report = verify_deployment.secret_reference(deployment.url, CLIENT_KEY, SECRET_VALUE, timeout=5)

    assert report["undefined_secret_refused"] == 422
    assert report["run"]["status"] == "failed"
    assert len(deployment.runs) == 1


@pytest.mark.parametrize(
    ("deployment", "message"),
    [
        # Compose did not hand the secret to the application.
        ("secret_unresolved", "Missing deployment secret reference SCRAPEYARD_SECRET_REHEARSAL_PROXY"),
        # The control proves nothing if an undefined name is accepted too.
        ("missing_secret_accepted", "a job naming an undefined secret"),
        ("secret_leaks", "appeared in the result"),
        ("password_leaks", "appeared in the result"),
    ],
    indirect=["deployment"],
)
def test_verifier_refuses_a_secret_that_is_not_resolved_or_shows(deployment, message, monkeypatch):
    monkeypatch.setattr(verify_deployment.time, "sleep", lambda _seconds: None)
    with pytest.raises(RehearsalFailure, match=message):
        verify_deployment.secret_reference(deployment.url, CLIENT_KEY, SECRET_VALUE, timeout=5)


@pytest.mark.parametrize("deployment", ["never_runs"], indirect=True)
def test_verifier_refuses_new_work_that_never_runs(deployment, monkeypatch):
    clock = iter(range(0, 1000, 1))
    monkeypatch.setattr(verify_deployment.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(verify_deployment.time, "monotonic", lambda: next(clock))

    with pytest.raises(RehearsalFailure, match="did not finish within 5s"):
        verify_deployment.run_new(deployment.url, CLIENT_KEY, timeout=5)


@pytest.mark.parametrize(
    ("deployment", "message"),
    [
        ("readiness_is_public", "/health/ready without a credential"),
        ("client_reads_readiness", "readiness with the client credential"),
        ("never_ready", "readiness: HTTP 503"),
        ("replay_starts_a_run", "submission was not replayed"),
    ],
    indirect=["deployment"],
)
def test_verifier_refuses_a_deployment_that_breaks_a_contract(
    deployment, message, tmp_path, monkeypatch
):
    monkeypatch.setattr(verify_deployment.time, "sleep", lambda _seconds: None)
    known_path = tmp_path / "known.json"
    verify_deployment.record(deployment.url, CLIENT_KEY, known_path, timeout=5)
    with pytest.raises(RehearsalFailure, match=message):
        verify_deployment.check(
            deployment.url, CLIENT_KEY, MONITOR_KEY, known_path, ready_timeout=0.2
        )


def test_known_config_is_refused_before_any_connection():
    config = yaml.safe_load(KNOWN_CONFIG)
    # RFC 6761 reserves .invalid, so no resolver or proxy can ever answer for it.
    assert config["target"]["url"] == "http://scrapeyard-rehearsal.invalid/"
    assert config["target"]["fetcher"] == "basic"
    assert config["project"] == PROJECT


@pytest.mark.skipif(os.geteuid() == 0, reason="the refusal is for an unprivileged caller")
def test_runner_refuses_to_run_without_root(tmp_path):
    result = subprocess.run(
        [str(RUNNER), "--candidate", str(tmp_path / "a"), "--previous", str(tmp_path / "b")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "run as root" in result.stderr


def _health_log(*seconds: float, exit_code: int = 0) -> list[dict[str, Any]]:
    return [
        {"Start": "2026-10-11T10:51:41.5Z", "End": f"2026-10-11T10:51:{41.5 + taken:012.9f}Z", "ExitCode": exit_code}
        for taken in seconds
    ]


def test_probe_health_compares_the_fastest_check_that_passed():
    # Docker trims a timestamp's trailing zeros and may write a zone offset.
    assert probe_health.fastest_seconds(_health_log(0.2, 2.4, 0.31)) == pytest.approx(0.2)
    offset = [
        {"Start": "2026-10-11T03:51:59.9-07:00", "End": "2026-10-11T03:52:00.150000001-07:00", "ExitCode": 0}
    ]
    assert probe_health.fastest_seconds(offset) == pytest.approx(0.25, abs=1e-6)
    # A check refused before the server was up is quick and proves nothing.
    refused_then_slow = _health_log(0.04, exit_code=1) + _health_log(2.8)
    assert probe_health.fastest_seconds(refused_then_slow) == pytest.approx(2.8)

    backwards = [{"Start": "2026-11-01T01:59:59.5-07:00", "End": "2026-11-01T01:00:00.1-08:00", "ExitCode": 0}]
    for log, message in (
        ([], "no health check that passed"),
        (_health_log(0.04, exit_code=1), "no health check that passed"),
        ([{"Start": "soon", "End": "later", "ExitCode": 0}], "not a Docker timestamp"),
        (backwards, "the clock was set back"),
    ):
        with pytest.raises(ValueError, match=message):
            probe_health.fastest_seconds(log)


@pytest.mark.parametrize(("seconds", "status"), [((0.2, 0.21, 2.9), 0), ((2.4, 2.6, 2.5), 1)])
def test_probe_health_fails_a_check_that_is_slow_every_time(seconds, status):
    done = subprocess.run(
        ["python3", "tests/rehearsal/probe_health.py"],
        input=json.dumps(_health_log(0.03, exit_code=1) + _health_log(*seconds)),
        capture_output=True,
        text=True,
    )

    assert done.returncode == status
    assert done.stdout.strip() == f"{min(seconds):.3f}"
    assert ("over the 0.5s this runner allows" in done.stderr) == bool(status)
