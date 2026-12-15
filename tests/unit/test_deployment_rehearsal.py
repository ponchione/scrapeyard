from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import release_artifact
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


def _extract_shell_function(text: str, name: str) -> str:
    start = text.index(f"\n{name}() {{\n")
    return text[start : text.index("\n}\n", start) + 3]


def _make_release(directory: Path, revision: str, images: dict[str, str], deploy_script: str) -> None:
    (directory / "source" / "security").mkdir(parents=True)
    (directory / "source" / "docker-compose.yml").write_text(
        "services:\n  scrapeyard: {}\n  redis: {}\n  egress-probe: {}\n"
        "networks:\n  backend:\n    ipam:\n      config:\n        - subnet: 172.30.0.0/24\n",
        encoding="utf-8",
    )
    deploy_path = directory / "source" / "security" / "deploy-secure-compose.sh"
    deploy_path.write_text(deploy_script, encoding="utf-8")
    deploy_path.chmod(0o755)
    (directory / "images.json").write_text(
        json.dumps({"services": {name: {"image": image} for name, image in images.items()}}),
        encoding="utf-8",
    )
    hexes = [image.removeprefix("sha256:") for image in images.values()]
    tar_manifest = [{"Config": f"blobs/sha256/{value}", "Layers": []} for value in hexes]
    with tarfile.open(directory / "images.tar", "w") as archive:
        data = json.dumps(tar_manifest).encode()
        member = tarfile.TarInfo("manifest.json")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    manifest = {
        "format": "scrapeyard-release-v1",
        "revision": revision,
        "images": images,
        "files": release_artifact.inventory(directory),
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _stripped_cov_env(extra: dict[str, str]) -> dict[str, str]:
    base = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("COV_CORE_") and key != "COVERAGE_PROCESS_START"
    }
    base.update(extra)
    return base


def test_runner_streams_image_events_across_restarts_and_refuses_preloaded_images():
    text = RUNNER.read_text(encoding="utf-8")
    assert "docker events --since" not in text
    assert "EVENTS_SINCE" not in text
    assert "docker events --filter type=image --format '{{.Action}} {{.Actor.ID}}'" in text
    assert '>> "$DIAGNOSTICS_DIR/image-events.txt"' in text

    cleanup = _extract_shell_function(text, "cleanup_resources")
    on_exit = _extract_shell_function(text, "on_exit")
    assert "stop_image_events" in cleanup
    assert "stop_image_events" in on_exit
    assert on_exit.index("stop_image_events") < on_exit.index("capture_diagnostics")
    assert text.index("assert_no_release_images") < text.index("PREFLIGHT_PASSED=1")
    assert text.index("assert_no_release_images") < text.index('rm -rf -- "$DIAGNOSTICS_DIR"')

    lifecycle_markers = [
        "\nstart_image_events\n",
        "\ndeploy candidate ",
        "\n  stop_image_events\n  BEFORE=",
        "\n  systemctl restart docker.service\n  start_image_events\n  await_unit docker-restart",
        "\n  systemctl kill --signal=KILL --kill-whom=main docker.service\n",
        "\n  start_image_events\n  echo \"docker_back_after_seconds=",
        "\n  await_unit docker-crash",
        "\n  stop_image_events\n  systemctl reset-failed docker.service",
        "\n  systemctl start docker.service\n  start_image_events\n  await_unit cold-start",
        "\nstop_image_events\nif grep -E -q '^pull '",
    ]
    positions = [text.index(marker) for marker in lifecycle_markers]
    assert positions == sorted(positions)
    # Every restart section stops the streamer before restarting Docker.
    crash_section_stop = text.index(
        "Killing the Docker daemon; it must come back without waiting for the boot service's stop..."
    )
    assert "\n  stop_image_events\n" in text[crash_section_stop : text.index("await_unit docker-crash")]


def test_image_event_streamer_lifecycle_across_restarts_and_exit(tmp_path):
    text = RUNNER.read_text(encoding="utf-8")
    functions = "\n".join(
        _extract_shell_function(text, name)
        for name in ("start_image_events", "stop_image_events", "cleanup_resources", "on_exit")
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    diagnostics = tmp_path / "diagnostics"
    diagnostics.mkdir()
    docker_stub = bin_dir / "docker"
    docker_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "events" ]]; then\n'
        '  echo "$$" >> "$STATE/event-pids"\n'
        '  n=$(( $(cat "$STATE/event-count" 2>/dev/null || echo 0) + 1 ))\n'
        '  echo "$n" > "$STATE/event-count"\n'
        '  echo "load sha256:run-$n"\n'
        "  exec sleep 60\n"
        "fi\n",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)

    harness = (
        "set -euo pipefail\n"
        'DIAGNOSTICS_DIR="$STATE/diagnostics"\n'
        'WORK_DIR=""\n'
        "BOOT_SERVICE_ACTIVE=0\n"
        "APPARMOR_PROFILE_ACTIVE=0\n"
        "ROUTE_ACTIVE=0\n"
        'HOST_LISTENER_PID=""\n'
        'CORRUPTED=""\n'
        "PREFLIGHT_PASSED=1\n"
        "CLEANUP_COMPLETE=0\n"
        'IMAGE_EVENTS_PID=""\n'
        'project_resources() { :; }\n'
        'remove_egress_policy() { :; }\n'
        'capture_diagnostics() { :; }\n'
        'scan_diagnostics() { :; }\n'
        + functions
        + "\n"
        "wait_event() {\n"
        '  local target=$1 deadline=$((SECONDS + 10))\n'
        '  while (( $(cat "$STATE/event-count" 2>/dev/null || echo 0) < target )); do\n'
        "    ((SECONDS < deadline)) || exit 99\n"
        "    sleep 0.02\n"
        "  done\n"
        "}\n"
        "start_image_events\n"
        "wait_event 1\n"
        'pid1="$IMAGE_EVENTS_PID"\n'
        '[[ -n "$pid1" ]] && kill -0 "$pid1"\n'
        "stop_image_events\n"
        '[[ -z "$IMAGE_EVENTS_PID" ]] && ! kill -0 "$pid1" 2>/dev/null\n'
        # Stopping again when already stopped is a clean no-op.
        "stop_image_events\n"
        # Restarting after a daemon restart appends to image-events.txt.
        "start_image_events\n"
        "wait_event 2\n"
        'pid2="$IMAGE_EVENTS_PID"\n'
        "stop_image_events\n"
        '! kill -0 "$pid2" 2>/dev/null\n'
        # cleanup_resources also stops and reaps an active streamer.
        "start_image_events\n"
        "wait_event 3\n"
        'pid3="$IMAGE_EVENTS_PID"\n'
        "cleanup_resources\n"
        '[[ -z "$IMAGE_EVENTS_PID" ]] && ! kill -0 "$pid3" 2>/dev/null\n'
        # on_exit stops and reaps an active streamer on non-zero failure.
        "CLEANUP_COMPLETE=0\n"
        "trap on_exit EXIT\n"
        "start_image_events\n"
        "wait_event 4\n"
        "exit 7\n"
    )
    (state_dir / "diagnostics").symlink_to(diagnostics)
    env = _stripped_cov_env({"PATH": f"{bin_dir}:{os.environ['PATH']}", "STATE": str(state_dir)})
    result = subprocess.run(["bash", "-c", harness], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 7, result.stderr
    assert (diagnostics / "image-events.txt").read_text(encoding="utf-8").splitlines() == [
        "load sha256:run-1",
        "load sha256:run-2",
        "load sha256:run-3",
        "load sha256:run-4",
    ]
    pids = [int(line) for line in (state_dir / "event-pids").read_text(encoding="utf-8").splitlines()]
    assert len(pids) == 4
    # Give the kernel a moment if needed, though wait() already reaped every child.
    deadline = time.monotonic() + 2
    for pid in pids:
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_preflight_refuses_preloaded_release_images_and_allows_clean_daemon(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    docker0 = tmp_path / "docker0"
    docker0.touch()
    with socket.socket() as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        probe_port = probe_sock.getsockname()[1]

    runner_copy = repo / "scripts" / "run_deployment_rehearsal.sh"
    text = RUNNER.read_text(encoding="utf-8")
    for old, new in (
        ('((EUID == 0)) || fail "run as root: the production wrapper installs host policy"', "true"),
        ("/sys/class/net/docker0", str(docker0)),
        ("HOST_PROBE_PORT=18999", f"HOST_PROBE_PORT={probe_port}"),
    ):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    runner_copy.write_text(text, encoding="utf-8")
    runner_copy.chmod(0o755)
    (repo / "scripts" / "release_artifact.py").symlink_to(Path("scripts/release_artifact.py").resolve())

    candidate_images = {
        "scrapeyard": "sha256:" + "1" * 64,
        "redis": "sha256:" + "2" * 64,
        "egress-probe": "sha256:" + "3" * 64,
    }
    previous_images = {
        "scrapeyard": "sha256:" + "4" * 64,
        "redis": "sha256:" + "2" * 64,
        "egress-probe": "sha256:" + "5" * 64,
    }
    deploy_stub = (
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$STATE/deployed"\n'
        'deadline=$((SECONDS + 5))\n'
        'while [[ ! -s "$STATE/event-pids" ]] && ((SECONDS < deadline)); do sleep 0.02; done\n'
        "exit 2\n"
    )
    candidate = tmp_path / "candidate"
    previous = tmp_path / "previous"
    _make_release(candidate, "a" * 40, candidate_images, deploy_stub)
    _make_release(previous, "b" * 40, previous_images, deploy_stub)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    (bin_dir / "docker").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "state = Path(os.environ['STATE'])\n"
        "with open(state / 'docker-calls', 'a') as handle:\n"
        "    handle.write(' '.join(args) + '\\n')\n"
        "cmd = args[0]\n"
        "if cmd == 'compose' and 'version' in args:\n"
        "    print('2.30.0')\n"
        "elif cmd == 'compose' and 'config' in args:\n"
        "    print(json.dumps({'networks': {'backend': {'ipam': {'config': [{'subnet': '172.30.0.0/24'}]}}}}))\n"
        "elif cmd == 'info':\n"
        "    print('overlay2')\n"
        "elif cmd == 'version':\n"
        "    print('28.0.0')\n"
        "elif cmd == 'image' and args[1] == 'inspect':\n"
        "    loaded = set(os.environ.get('LOADED_IMAGES', '').split())\n"
        "    sys.exit(0 if args[-1] in loaded else 1)\n"
        "elif cmd == 'network' and args[1] == 'ls':\n"
        "    if not any(arg.startswith('--filter') for arg in args) and '-q' in args:\n"
        "        print('bridge')\n"
        "elif cmd == 'network' and args[1] == 'inspect':\n"
        "    print(json.dumps([{'Name': 'bridge', 'IPAM': {'Config': [{'Subnet': '172.17.0.0/16'}]}}]))\n"
        "elif cmd == 'events':\n"
        "    with open(state / 'event-pids', 'a') as handle:\n"
        "        handle.write(f'{os.getpid()}\\n')\n"
        "    print('load ' + 'sha256:' + '1' * 64, flush=True)\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    (bin_dir / "iptables").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (bin_dir / "ip").write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == "-4 route get 1.1.1.1" ]]; then\n'
        '  echo "1.1.1.1 via 10.0.0.1 dev eth0 src 10.0.0.2"\n'
        "fi\n",
        encoding="utf-8",
    )
    for tool in (bin_dir / "docker", bin_dir / "iptables", bin_dir / "ip"):
        tool.chmod(0o755)

    diagnostics = tmp_path / "diagnostics"
    diagnostics.mkdir()
    sentinel = diagnostics / "keep-me"
    sentinel.write_text("do not wipe before preflight passes", encoding="utf-8")

    # Case 1 & 2: Any candidate or previous image ID present on the daemon fails preflight.
    for preloaded in (candidate_images["scrapeyard"], previous_images["egress-probe"]):
        env = _stripped_cov_env(
            {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "STATE": str(state_dir),
                "LOADED_IMAGES": preloaded,
                "SCRAPEYARD_REHEARSAL_DIAGNOSTICS_DIR": str(diagnostics),
            }
        )
        refused = subprocess.run(
            [str(runner_copy), "--candidate", str(candidate), "--previous", str(previous)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert refused.returncode == 2
        assert "is already loaded" in refused.stderr
        assert "use an isolated Docker host" in refused.stderr
        assert sentinel.exists()
        assert not (state_dir / "deployed").exists()

    # Case 3: Clean daemon passes preflight, starts the event streamer, and reaps it on exit.
    (state_dir / "docker-calls").unlink()
    clean_env = _stripped_cov_env(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STATE": str(state_dir),
            "LOADED_IMAGES": "",
            "SCRAPEYARD_REHEARSAL_DIAGNOSTICS_DIR": str(diagnostics),
        }
    )
    passed = subprocess.run(
        [str(runner_copy), "--candidate", str(candidate), "--previous", str(previous)],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert passed.returncode == 2
    assert (state_dir / "deployed").exists()
    calls = (state_dir / "docker-calls").read_text(encoding="utf-8").splitlines()
    for image in {*candidate_images.values(), *previous_images.values()}:
        assert f"image inspect {image}" in calls
    assert "events --filter type=image --format {{.Action}} {{.Actor.ID}}" in calls
    assert (diagnostics / "image-events.txt").read_text(encoding="utf-8").splitlines() == [
        "load " + candidate_images["scrapeyard"]
    ]
    event_pid = int((state_dir / "event-pids").read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(event_pid, 0)
