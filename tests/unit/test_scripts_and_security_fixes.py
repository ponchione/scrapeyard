"""Regression tests for scripts, security tooling, and Dockerfile fixes."""

from __future__ import annotations

import fcntl
import hashlib
import http.server
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import threading
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from scripts import audit_dependencies, qualification_backup, smoke_install_distribution

REPO_ROOT = Path(__file__).resolve().parents[2]


def _extract_bash_function(text: str, name: str) -> str:
    multiline = f"\n{name}() {{\n"
    if multiline in text:
        start = text.index(multiline)
        end = text.index("\n}\n", start) + 3
        return text[start:end]
    oneline = f"\n{name}() {{ "
    start = text.index(oneline)
    end = text.index("\n", start + 1) + 1
    return text[start:end]


# ---------------------------------------------------------------------------
# 1. security/deploy-release.sh: oneshot activating/deactivating/reloading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["scrapeyard-backup.service", "scrapeyard-promote.service"])
@pytest.mark.parametrize("state", ["active", "activating", "deactivating", "reloading"])
def test_deploy_release_finish_treats_busy_oneshot_units_as_running(
    tmp_path: Path, unit: str, state: str
) -> None:
    """deploy-release.sh finish() must not call recover_application while backup/promote is busy."""
    script_text = (REPO_ROOT / "security/deploy-release.sh").read_text(encoding="utf-8")
    unit_is_busy = _extract_bash_function(script_text, "unit_is_busy")
    finish = _extract_bash_function(script_text, "finish")
    say = _extract_bash_function(script_text, "say")

    calls = tmp_path / "calls"
    harness = (
        "set -euo pipefail\n"
        'BACKUP_UNIT=scrapeyard-backup.service\n'
        'PROMOTE_UNIT=scrapeyard-promote.service\n'
        'MAINTENANCE=1\n'
        'WORK=""\n'
        'INCOMING=""\n'
        f'BUSY_UNIT="{unit}"\n'
        f'BUSY_STATE="{state}"\n'
        f'CALLS="{calls}"\n'
        'systemctl() {\n'
        '  if [[ "$1" == is-active && "$2" == "$BUSY_UNIT" ]]; then\n'
        '    echo "$BUSY_STATE"\n'
        '    [[ "$BUSY_STATE" == active ]]\n'
        '    return\n'
        '  fi\n'
        '  echo inactive\n'
        '  return 3\n'
        '}\n'
        'recover_application() { echo "recover_application" >> "$CALLS"; }\n'
        + say
        + unit_is_busy
        + finish
        + "trap finish EXIT\nexit 2\n"
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)

    assert result.returncode == 2
    assert (
        "the backup or a promotion is still running; it starts or leaves the application itself"
        in result.stdout
    )
    assert not calls.exists()


@pytest.mark.parametrize("state", ["inactive", "failed", ""])
def test_deploy_release_finish_recovers_application_when_units_are_not_busy(
    tmp_path: Path, state: str
) -> None:
    script_text = (REPO_ROOT / "security/deploy-release.sh").read_text(encoding="utf-8")
    unit_is_busy = _extract_bash_function(script_text, "unit_is_busy")
    finish = _extract_bash_function(script_text, "finish")
    say = _extract_bash_function(script_text, "say")

    calls = tmp_path / "calls"
    harness = (
        "set -euo pipefail\n"
        'BACKUP_UNIT=scrapeyard-backup.service\n'
        'PROMOTE_UNIT=scrapeyard-promote.service\n'
        'MAINTENANCE=1\n'
        'WORK=""\n'
        'INCOMING=""\n'
        f'UNIT_STATE="{state}"\n'
        f'CALLS="{calls}"\n'
        'systemctl() {\n'
        '  [[ -z "$UNIT_STATE" ]] || echo "$UNIT_STATE"\n'
        '  return 3\n'
        '}\n'
        'recover_application() { echo "recover_application" >> "$CALLS"; }\n'
        + say
        + unit_is_busy
        + finish
        + "trap finish EXIT\nexit 2\n"
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)

    assert result.returncode == 2
    assert calls.read_text(encoding="utf-8").splitlines() == ["recover_application"]


def test_deploy_release_end_to_end_activating_backup_skips_recovery_without_system_zstd(
    tmp_path: Path,
) -> None:
    """Exercise the full deploy-release.sh script even on hosts without system zstd."""
    bin_dir = tmp_path / "bin"
    releases = tmp_path / "releases"
    state = tmp_path / "state"
    work = tmp_path / "work"
    lock = tmp_path / "lock"
    for directory in (bin_dir, releases, state, work, lock):
        directory.mkdir()

    old = "scrapeyard-release-" + "a" * 40
    new_commit = "b" * 40
    new = f"scrapeyard-release-{new_commit}"

    def make_release(path: Path, rev_char: str) -> None:
        (path / "source/sql").mkdir(parents=True)
        (path / "source/scripts").mkdir()
        (path / "source/sql/001.sql").write_text("CREATE TABLE jobs (id);\n", encoding="utf-8")
        (path / "manifest.json").write_text(json.dumps({"revision": rev_char * 40}), encoding="utf-8")
        (path / "source/scripts/release_artifact.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")

    make_release(releases / old, "a")
    current = releases / "current"
    current.symlink_to(releases / old)

    build = tmp_path / "build"
    make_release(build / new, "b")
    archive = tmp_path / f"{new}.tar.zst"
    with tarfile.open(archive, "w") as tar:
        tar.add(build / new, arcname=new)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()

    # GNU tar --zstd pipes through zstd -d; exec cat passes the uncompressed tar through.
    (bin_dir / "zstd").write_text("#!/bin/bash\nexec cat\n", encoding="utf-8")
    (bin_dir / "zstd").chmod(0o755)

    calls = tmp_path / "calls"
    (bin_dir / "systemctl").write_text(
        "#!/bin/bash\nset -eu\n"
        'echo "systemctl $*" >> "$CALLS"\n'
        'now=$(date -u +%Y-%m-%dT%H:%M:%SZ)\n'
        'case "$1 $2" in\n'
        '  "start scrapeyard-health.service")\n'
        '    printf \'{"checked_at":"%s","status":"ok","results":[]}\' "$now" > "$STATE/health.json" ;;\n'
        '  "start scrapeyard-backup.service")\n'
        '    echo inactive > "$STATE/app"; exit 1 ;;\n'
        '  "is-active scrapeyard-backup.service")\n'
        '    echo activating; exit 3 ;;\n'
        '  "is-active scrapeyard.service")\n'
        '    echo inactive; exit 3 ;;\n'
        '  "is-active "*) echo inactive; exit 3 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (bin_dir / "systemctl").chmod(0o755)

    script = tmp_path / "deploy-release.sh"
    text = (REPO_ROOT / "security/deploy-release.sh").read_text(encoding="utf-8")
    for old_line, new_line in (
        ("((EUID == 0)) || fail", "true || fail"),
        ("RELEASES=/srv/scrapeyard-releases", f"RELEASES={releases}"),
        ("CURRENT=/srv/scrapeyard-releases/current", f"CURRENT={current}"),
        ("WORK_ROOT=/var/backups/scrapeyard", f"WORK_ROOT={work}"),
        ("LOCK_DIR=/run/scrapeyard", f"LOCK_DIR={lock}"),
        ("BACKUP_STATUS=/var/lib/scrapeyard/backup-status.json", f"BACKUP_STATUS={state / 'backup.json'}"),
        ("HEALTH_STATUS=/var/lib/scrapeyard/health-status.json", f"HEALTH_STATUS={state / 'health.json'}"),
        ("RELEASE_TOOL=/usr/local/sbin/scrapeyard-release", f"RELEASE_TOOL={bin_dir / 'release'}"),
        ("UPLOAD_TOOL=/usr/local/sbin/scrapeyard-release-upload", f"UPLOAD_TOOL={bin_dir / 'upload'}"),
        ("START_WAIT=120", "START_WAIT=1"),
    ):
        assert text.count(old_line) == 1
        text = text.replace(old_line, new_line)
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)

    result = subprocess.run(
        [str(script), str(archive), checksum],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "STATE": str(state),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert (
        "the backup or a promotion is still running; it starts or leaves the application itself"
        in result.stdout
    )
    assert "systemctl restart scrapeyard.service" not in calls.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. scripts/run_release_qualification.sh: scan_diagnostics in on_exit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("leak_kind", "leak_file", "leak_content"),
    [
        ("api_key", "scrapeyard.log", "leaked item15-qualification-secret-123456 here\n"),
        ("encryption_key", "scrapeyard.log", "leaked enc-key-secret-abcdef here\n"),
        ("sqlite_header", "dump.txt", r"SQLite format 3\000binary\n"),
        ("db_file", "jobs.db", "placeholder\n"),
    ],
)
def test_release_qualification_on_exit_deletes_leaked_diagnostics_on_failure(
    tmp_path: Path, leak_kind: str, leak_file: str, leak_content: str
) -> None:
    script_text = (REPO_ROOT / "scripts/run_release_qualification.sh").read_text(encoding="utf-8")
    fail_fn = _extract_bash_function(script_text, "fail")
    scan_fn = _extract_bash_function(script_text, "scan_diagnostics")
    on_exit_fn = _extract_bash_function(script_text, "on_exit")

    diag_dir = tmp_path / "diagnostics"
    cleaned = tmp_path / "cleaned"
    harness = (
        "set -euo pipefail\n"
        f'DIAGNOSTICS_DIR="{diag_dir}"\n'
        'API_KEY="item15-qualification-secret-123456"\n'
        'ENCRYPTION_KEY="enc-key-secret-abcdef"\n'
        'DIAGNOSTICS_LEAKED=0\n'
        'CLEANUP_COMPLETE=0\n'
        + fail_fn
        + scan_fn
        + 'capture_diagnostics() {\n'
        '  mkdir -p "$DIAGNOSTICS_DIR"\n'
        f'  printf %b "{leak_content}" > "$DIAGNOSTICS_DIR/{leak_file}"\n'
        '}\n'
        f'cleanup_resources() {{ touch "{cleaned}"; CLEANUP_COMPLETE=1; }}\n'
        + on_exit_fn
        + "trap on_exit EXIT\nexit 1\n"
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)

    assert result.returncode == 1
    assert not diag_dir.exists(), f"{leak_kind} leak should have deleted diagnostics"
    assert cleaned.exists()


@pytest.mark.parametrize("api_key", ["item15-qualification-secret-123456", ""])
def test_release_qualification_on_exit_retains_clean_diagnostics_on_failure(
    tmp_path: Path, api_key: str
) -> None:
    script_text = (REPO_ROOT / "scripts/run_release_qualification.sh").read_text(encoding="utf-8")
    fail_fn = _extract_bash_function(script_text, "fail")
    scan_fn = _extract_bash_function(script_text, "scan_diagnostics")
    on_exit_fn = _extract_bash_function(script_text, "on_exit")

    diag_dir = tmp_path / "diagnostics"
    cleaned = tmp_path / "cleaned"
    harness = (
        "set -euo pipefail\n"
        f'DIAGNOSTICS_DIR="{diag_dir}"\n'
        f'API_KEY="{api_key}"\n'
        'ENCRYPTION_KEY=""\n'
        'DIAGNOSTICS_LEAKED=0\n'
        'CLEANUP_COMPLETE=0\n'
        + fail_fn
        + scan_fn
        + 'capture_diagnostics() {\n'
        '  mkdir -p "$DIAGNOSTICS_DIR"\n'
        '  echo "benign failure log" > "$DIAGNOSTICS_DIR/scrapeyard.log"\n'
        '}\n'
        f'cleanup_resources() {{ touch "{cleaned}"; CLEANUP_COMPLETE=1; }}\n'
        + on_exit_fn
        + "trap on_exit EXIT\nexit 1\n"
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)

    assert result.returncode == 1
    assert (diag_dir / "scrapeyard.log").read_text(encoding="utf-8") == "benign failure log\n"
    assert cleaned.exists()


def test_release_qualification_scan_failure_on_success_path_does_not_recreate_diagnostics(
    tmp_path: Path,
) -> None:
    script_text = (REPO_ROOT / "scripts/run_release_qualification.sh").read_text(encoding="utf-8")
    fail_fn = _extract_bash_function(script_text, "fail")
    scan_fn = _extract_bash_function(script_text, "scan_diagnostics")
    on_exit_fn = _extract_bash_function(script_text, "on_exit")

    diag_dir = tmp_path / "diagnostics"
    diag_dir.mkdir()
    (diag_dir / "graceful-shutdown.log").write_text("secret-key-999\n", encoding="utf-8")
    captured_again = tmp_path / "captured-again"
    cleaned = tmp_path / "cleaned"
    harness = (
        "set -euo pipefail\n"
        f'DIAGNOSTICS_DIR="{diag_dir}"\n'
        'API_KEY="secret-key-999"\n'
        'ENCRYPTION_KEY=""\n'
        'DIAGNOSTICS_LEAKED=0\n'
        'CLEANUP_COMPLETE=0\n'
        + fail_fn
        + scan_fn
        + f'capture_diagnostics() {{ touch "{captured_again}"; mkdir -p "$DIAGNOSTICS_DIR"; }}\n'
        + f'cleanup_resources() {{ touch "{cleaned}"; CLEANUP_COMPLETE=1; }}\n'
        + on_exit_fn
        + 'trap on_exit EXIT\nscan_diagnostics "$API_KEY"\n'
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)

    assert result.returncode == 2
    assert not diag_dir.exists()
    assert not captured_again.exists()
    assert cleaned.exists()


# ---------------------------------------------------------------------------
# 3. Dockerfile: Camoufox pre-warming in same layer before chmod -R a-w
# ---------------------------------------------------------------------------


def test_dockerfile_prewarms_camoufox_before_making_cache_readonly_in_same_layer() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile[dockerfile.index("AS runtime") :]
    user_switch = runtime.index("USER 10001:10001")
    before_user = runtime[:user_switch]
    after_user = runtime[user_switch:]

    prewarm = (
        "python -c 'from camoufox.utils import launch_options; "
        '[launch_options(os=os, headless=True) for os in ("linux", "windows", "macos")]\''
    )
    readonly_chmod = 'chmod -R a-w "${PLAYWRIGHT_BROWSERS_PATH}" "${XDG_CACHE_HOME}" /opt/node'

    assert prewarm in before_user
    assert readonly_chmod in before_user
    assert before_user.index(prewarm) < before_user.index(readonly_chmod)
    # No separate chmod u+w copy-up layer over the read-only browser cache.
    assert 'chmod u+w "${XDG_CACHE_HOME}/camoufox"' not in dockerfile
    # Offline non-root verification after switching users remains intact.
    assert f"RUN --network=none {prewarm}" in after_user


# ---------------------------------------------------------------------------
# 4. scripts/deploy_production.sh: dynamic remote $HOME
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("remote_home", "expected_remote"),
    [
        ("/root", "/root/scrapeyard-release-" + "c" * 40 + ".tar.zst"),
        ("/srv/deploy/", "/srv/deploy/scrapeyard-release-" + "c" * 40 + ".tar.zst"),
        ("/home/operator", "/home/operator/scrapeyard-release-" + "c" * 40 + ".tar.zst"),
    ],
)
def test_deploy_production_uses_remote_home_directory(
    tmp_path: Path, remote_home: str, expected_remote: str
) -> None:
    commit = "c" * 40
    name = f"scrapeyard-release-{commit}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"

    archive_bytes = b"fake-zstd-archive"
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    artifact_zip = tmp_path / "artifact.zip"
    with zipfile.ZipFile(artifact_zip, "w") as zf:
        zf.writestr(f"{name}.tar.zst", archive_bytes)
        zf.writestr(f"{name}.tar.zst.sha256", f"{archive_sha}  {name}.tar.zst\n")
    zip_digest = "sha256:" + hashlib.sha256(artifact_zip.read_bytes()).hexdigest()

    (bin_dir / "gh").write_text(
        "#!/bin/bash\nset -eu\n"
        'case "$*" in\n'
        '  "repo view "*) echo "org/repo" ;;\n'
        '  "api repos/org/repo/actions/runs/42 "*) printf ".github/workflows/release-rehearsal.yml\\tworkflow_dispatch\\tsuccess\\tmain\\n" ;;\n'
        f'  "api repos/org/repo/actions/runs/42/artifacts "*) printf "99\\t{name}\\t{zip_digest}\\tfalse\\n" ;;\n'
        f'  "api repos/org/repo/actions/artifacts/99/zip") cat "{artifact_zip}" ;;\n'
        '  *) echo "unexpected gh: $*" >&2; exit 64 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (bin_dir / "gh").chmod(0o755)
    (bin_dir / "git").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "ssh").write_text(
        "#!/bin/bash\nset -eu\n"
        'echo "ssh $*" >> "$CALLS"\n'
        'if [[ "$2" == *\'$HOME\'* ]]; then\n'
        f'  printf %s "{remote_home}"\n'
        '  exit 0\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (bin_dir / "ssh").chmod(0o755)
    (bin_dir / "scp").write_text(
        '#!/bin/bash\nset -eu\necho "scp $*" >> "$CALLS"\n',
        encoding="utf-8",
    )
    (bin_dir / "scp").chmod(0o755)

    result = subprocess.run(
        [str(REPO_ROOT / "scripts/deploy_production.sh"), "42", "root@prod.example"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    logged = calls.read_text(encoding="utf-8").splitlines()
    assert any(line.endswith(f"root@prod.example:{expected_remote}") for line in logged), logged
    assert any(
        f"/usr/local/sbin/scrapeyard-deploy '{expected_remote}' '{archive_sha}'" in line
        for line in logged
    ), logged


@pytest.mark.parametrize("bad_home", ["", "relative/home", "/home/bad'quote"])
def test_deploy_production_rejects_empty_or_unsafe_remote_home(
    tmp_path: Path, bad_home: str
) -> None:
    commit = "d" * 40
    name = f"scrapeyard-release-{commit}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"

    archive_bytes = b"fake-zstd-archive"
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    artifact_zip = tmp_path / "artifact.zip"
    with zipfile.ZipFile(artifact_zip, "w") as zf:
        zf.writestr(f"{name}.tar.zst", archive_bytes)
        zf.writestr(f"{name}.tar.zst.sha256", f"{archive_sha}  {name}.tar.zst\n")
    zip_digest = "sha256:" + hashlib.sha256(artifact_zip.read_bytes()).hexdigest()

    (bin_dir / "gh").write_text(
        "#!/bin/bash\nset -eu\n"
        'case "$*" in\n'
        '  "repo view "*) echo "org/repo" ;;\n'
        '  "api repos/org/repo/actions/runs/42 "*) printf ".github/workflows/release-rehearsal.yml\\tworkflow_dispatch\\tsuccess\\tmain\\n" ;;\n'
        f'  "api repos/org/repo/actions/runs/42/artifacts "*) printf "99\\t{name}\\t{zip_digest}\\tfalse\\n" ;;\n'
        f'  "api repos/org/repo/actions/artifacts/99/zip") cat "{artifact_zip}" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (bin_dir / "gh").chmod(0o755)
    (bin_dir / "git").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "ssh").write_text(
        "#!/bin/bash\nset -eu\n"
        'printf %s "$BAD_HOME"\n',
        encoding="utf-8",
    )
    (bin_dir / "ssh").chmod(0o755)
    (bin_dir / "scp").write_text(
        '#!/bin/bash\necho "scp $*" >> "$CALLS"\n',
        encoding="utf-8",
    )
    (bin_dir / "scp").chmod(0o755)

    result = subprocess.run(
        [str(REPO_ROOT / "scripts/deploy_production.sh"), "42", "root@prod.example"],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "BAD_HOME": bad_home,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "safe remote home directory" in result.stderr
    assert not calls.exists()


# ---------------------------------------------------------------------------
# 5. scripts/qualification_backup.py & security/backup.sh
# ---------------------------------------------------------------------------


def _seed_minimal_data(root: Path) -> None:
    db_dir = root / "db"
    result_dir = root / "results" / "project" / "job" / "run-1"
    adaptive_dir = root / "adaptive" / "project"
    db_dir.mkdir(parents=True)
    result_dir.mkdir(parents=True)
    adaptive_dir.mkdir(parents=True)
    (result_dir / "results.json").write_text('{"known":"value"}\n', encoding="utf-8")
    (adaptive_dir / "selectors.json").write_text('{"selector":"h1"}\n', encoding="utf-8")

    for database, migrations in qualification_backup.REQUIRED_MIGRATION_FILES.items():
        with closing(sqlite3.connect(db_dir / database)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """CREATE TABLE schema_migrations (
                       migration_id TEXT PRIMARY KEY,
                       filename TEXT NOT NULL UNIQUE,
                       checksum TEXT NOT NULL,
                       applied_at TEXT NOT NULL
                   )"""
            )
            for filename in migrations:
                sql = (REPO_ROOT / "sql" / filename).read_text(encoding="utf-8")
                db.executescript(sql)
                db.execute(
                    """INSERT INTO schema_migrations
                           (migration_id, filename, checksum, applied_at)
                       VALUES (?, ?, ?, ?)""",
                    (
                        filename.split("_", 1)[0],
                        filename,
                        hashlib.sha256(sql.encode("utf-8")).hexdigest(),
                        "2026-07-12T00:00:00+00:00",
                    ),
                )

    with closing(sqlite3.connect(db_dir / "jobs.db")) as db, db:
        db.execute(
            """INSERT INTO jobs
                   (job_id, project, name, status, config_yaml, created_at)
               VALUES ('job-1', 'project', 'job', 'complete', '{}',
                       '2026-07-12T00:00:00+00:00')"""
        )
        db.execute(
            """INSERT INTO job_runs
                   (run_id, job_id, status, trigger, config_hash, started_at,
                    heartbeat_at, completed_at)
               VALUES ('run-1', 'job-1', 'complete', 'adhoc', 'hash',
                       '2026-07-12T00:00:00+00:00',
                       '2026-07-12T00:00:00+00:00',
                       '2026-07-12T00:00:00+00:00')"""
        )
    with closing(sqlite3.connect(db_dir / "results_meta.db")) as db, db:
        db.execute(
            """INSERT INTO results_meta
                   (job_id, project, run_id, status, record_count, file_path, created_at)
               VALUES ('job-1', 'project', 'run-1', 'complete', 1, ?,
                       '2026-07-12T00:00:00+00:00')""",
            (str(result_dir.resolve()),),
        )


def test_qualification_backup_handles_sqlite_uri_special_characters_in_paths(tmp_path: Path) -> None:
    special = tmp_path / "dir #1?q=100%25"
    data = special / "data"
    backup = special / "backup #2?x=1"
    restored = special / "restored #3?y=2"
    _seed_minimal_data(data)

    manifest = qualification_backup.create_backup(data, backup, quiesced=True)
    validated = qualification_backup.validate_backup(backup)
    qualification_backup.restore_backup(backup, restored)

    assert manifest["required_databases"] == ["jobs.db", "errors.db", "results_meta.db"]
    assert validated["row_counts"]["jobs.db:jobs"] == 1
    assert (restored / "results/project/job/run-1/results.json").is_file()


def test_qualification_backup_main_respects_explicit_empty_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["qualification_backup.py", "validate", "--backup", "/nope"])
    with pytest.raises(SystemExit) as exc_info:
        qualification_backup.main([])
    assert exc_info.value.code == 2


def test_backup_script_envelope_quotes_special_characters_in_db_dir(tmp_path: Path) -> None:
    db_dir = tmp_path / "db #1?q=100%25"
    db_dir.mkdir()
    with closing(sqlite3.connect(db_dir / "jobs.db")) as db, db:
        db.execute("CREATE TABLE jobs (job_id TEXT, config_yaml TEXT)")
        db.execute(
            "INSERT INTO jobs VALUES (?, ?)",
            ("job-1", "syenc:v1:key-42:nonce:ciphertext"),
        )

    text = (REPO_ROOT / "security/backup.sh").read_text(encoding="utf-8")
    start = text.index("python - \"$@\" <<'PY'\n") + len("python - \"$@\" <<'PY'\n")
    program = text[start : text.index("\nPY\n}\n", start)]
    ask_py = tmp_path / "ask.py"
    ask_py.write_text(program, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ask_py), "envelope", "job-1"],
        env={**os.environ, "SCRAPEYARD_DB_DIR": str(db_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "key-42"


def test_backup_script_resume_does_not_disturb_active_locked_backup(tmp_path: Path) -> None:
    lock_dir = tmp_path / "run"
    lock_dir.mkdir(mode=0o700)
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    stage = backups / ".stage.active"
    stage.mkdir()
    marker = lock_dir / "backup-stopped-application"
    marker.touch()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "systemctl").write_text(
        '#!/bin/bash\necho "systemctl $*" >> "$CALLS"\n', encoding="utf-8"
    )
    (bin_dir / "systemctl").chmod(0o755)

    script = tmp_path / "backup.sh"
    text = (REPO_ROOT / "security/backup.sh").read_text(encoding="utf-8")
    for old_line, new_line in (
        ('((EUID == 0)) || fail "run as root"', 'true || fail "run as root"'),
        ("LOCK_DIR=/run/scrapeyard", f"LOCK_DIR={lock_dir}"),
        ("BACKUP_DIR=/var/backups/scrapeyard", f"BACKUP_DIR={backups}"),
    ):
        assert text.count(old_line) == 1
        text = text.replace(old_line, new_line)
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)

    with (lock_dir / "backup.lock").open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        result = subprocess.run(
            [str(script), "resume"],
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls)},
            capture_output=True,
            text=True,
            check=False,
        )

    assert result.returncode == 0, result.stderr
    assert not calls.exists()
    assert marker.exists()
    assert stage.exists()


# ---------------------------------------------------------------------------
# 6. security/manage-release.sh: describe_outcome avoids SIGPIPE / word splitting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("inspect_exit", "expected_fragment"),
    [
        (0, "the application is running the release that was not promoted"),
        (1, "the application is still running the earlier release"),
    ],
)
def test_manage_release_describe_outcome_handles_multiple_containers_without_sigpipe(
    tmp_path: Path, inspect_exit: int, expected_fragment: str
) -> None:
    script_text = (REPO_ROOT / "security/manage-release.sh").read_text(encoding="utf-8")
    describe_fn = _extract_bash_function(script_text, "describe_outcome")

    release = tmp_path / "release-new"
    release.mkdir()
    (release / "manifest.json").write_text(
        json.dumps({"images": {"scrapeyard": "sha256:new"}}), encoding="utf-8"
    )
    current = tmp_path / "current"
    current.symlink_to(tmp_path / "release-old")
    calls = tmp_path / "calls"

    harness = (
        "set -euo pipefail\n"
        f'CURRENT="{current}"\n'
        f'CALLS="{calls}"\n'
        'application_containers() { printf "app1\\napp2\\napp3\\n"; }\n'
        'docker() {\n'
        '  echo "docker $*" >> "$CALLS"\n'
        f'  if (( {inspect_exit} != 0 )); then return {inspect_exit}; fi\n'
        '  echo "sha256:new"\n'
        '}\n'
        + describe_fn
        + f'describe_outcome "{release}"\n'
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert expected_fragment in result.stdout
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "docker inspect --format {{.Image}} app1"
    ]


# ---------------------------------------------------------------------------
# 7. security/upload-release-r2.sh: creates missing parent directory
# ---------------------------------------------------------------------------


def test_upload_release_r2_creates_missing_work_root_before_mktemp(tmp_path: Path) -> None:
    commit = "e" * 40
    name = f"scrapeyard-release-{commit}"
    releases = tmp_path / "releases"
    releases.mkdir()
    work_root = tmp_path / "missing-parent/scrapeyard"
    store = tmp_path / "backup-store.json"
    store.write_text(
        json.dumps(
            {
                "access_key_id": "key",
                "secret_access_key": "secret",
                "endpoint": "https://r2.example",
                "bucket": "backups",
            }
        ),
        encoding="utf-8",
    )
    archive = tmp_path / f"{name}.tar.zst"
    archive.write_bytes(b"archive-bytes")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(
        "#!/bin/bash\nset -eu\n"
        'cat >/dev/null\n'
        'if [[ "$*" == *"--head"* ]]; then printf 404; else printf 200; fi\n',
        encoding="utf-8",
    )
    (bin_dir / "curl").chmod(0o755)

    script = tmp_path / "upload-release-r2.sh"
    text = (REPO_ROOT / "security/upload-release-r2.sh").read_text(encoding="utf-8")
    for old_line, new_line in (
        ("releases=/srv/scrapeyard-releases", f"releases={releases}"),
        ("store=/etc/scrapeyard/backup-store.json", f"store={store}"),
        ("work_root=/var/backups/scrapeyard", f"work_root={work_root}"),
    ):
        assert text.count(old_line) == 1
        text = text.replace(old_line, new_line)
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)

    result = subprocess.run(
        [str(script), name, str(archive)],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert work_root.is_dir()
    assert work_root.stat().st_mode & 0o777 == 0o700
    assert list(work_root.iterdir()) == []


class _Store(http.server.BaseHTTPRequestHandler):
    """An R2 stand-in that never replaces an object and can lose an answer."""

    objects: dict[str, bytes]
    lose_answers: bool

    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        name = self.path.rsplit("/", 1)[-1]
        if name in self.objects:
            self._answer(412)
            return
        self.objects[name] = body
        if self.lose_answers:
            self.close_connection = True
        else:
            self._answer(200)

    def do_HEAD(self) -> None:
        body = self.objects.get(self.path.rsplit("/", 1)[-1])
        self._answer(404 if body is None else 200, body or b"")

    def _answer(self, status: int, body: bytes = b"") -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", f'"{hashlib.md5(body, usedforsecurity=False).hexdigest()}"')
        self.end_headers()

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.mark.parametrize("script_name", ["backup-upload-r2.sh", "upload-release-r2.sh"])
@pytest.mark.parametrize("stored", ["nothing", "the archive alone", "other bytes"])
def test_an_upload_the_store_already_has_counts_only_with_the_same_bytes(
    tmp_path: Path, script_name: str, stored: str
) -> None:
    name = f"scrapeyard-release-{'e' * 40}"
    archive = tmp_path / f"{name}.tar.zst"
    archive.write_bytes(b"archive-bytes")
    checksum = tmp_path / f"{archive.name}.sha256"
    checksum.write_text(f"{hashlib.sha256(b'archive-bytes').hexdigest()}  {archive.name}\n")
    before = {
        "nothing": {},
        "the archive alone": {archive.name: b"archive-bytes"},
        "other bytes": {archive.name: b"brchive-bytes"},
    }[stored]

    class Store(_Store):
        objects = dict(before)
        lose_answers = True

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Store)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store = tmp_path / "backup-store.json"
    store.write_text(
        json.dumps(
            {
                "access_key_id": "key",
                "secret_access_key": "secret",
                "endpoint": f"http://127.0.0.1:{server.server_port}",
                "bucket": "backups",
            }
        )
    )
    script = tmp_path / script_name
    text = (REPO_ROOT / "security" / script_name).read_text(encoding="utf-8")
    text = text.replace("store=/etc/scrapeyard/backup-store.json", f"store={store}")
    text = text.replace("work_root=/var/backups/scrapeyard", f"work_root={tmp_path / 'work'}")
    script.write_text(re.sub(r"--retry-delay \d+", "--retry-delay 1", text), encoding="utf-8")
    arguments = [str(archive)] if script_name.startswith("backup") else [name, str(archive)]
    try:
        result = subprocess.run(
            ["bash", str(script), *arguments], capture_output=True, text=True, check=False
        )
    finally:
        server.shutdown()
        server.server_close()

    if stored == "other bytes":
        assert result.returncode == 1
        assert "already holds another" in result.stderr
        assert Store.objects == before
    else:
        assert result.returncode == 0, result.stderr
        assert Store.objects == {
            archive.name: b"archive-bytes",
            checksum.name: checksum.read_bytes(),
        }


# ---------------------------------------------------------------------------
# 8. scripts/audit_dependencies.py: clean error on export-production RuntimeError
# ---------------------------------------------------------------------------


def test_audit_dependencies_export_production_reports_runtime_error_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original_export = audit_dependencies.export_production_requirements

    def missing_poetry(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("poetry")

    monkeypatch.setattr(
        audit_dependencies,
        "export_production_requirements",
        lambda path: original_export(path, runner=missing_poetry),
    )
    output = tmp_path / "requirements.txt"

    code = audit_dependencies.main(["export-production", "--output", str(output)])

    captured = capsys.readouterr()
    assert code == 2
    assert "Poetry is required to export production dependencies" in captured.err
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# 10. scripts/smoke_install_distribution.py: dead branch removed
# ---------------------------------------------------------------------------


def test_smoke_install_distribution_has_clean_python_path_fallback() -> None:
    source = (REPO_ROOT / "scripts/smoke_install_distribution.py").read_text(encoding="utf-8")
    assert 'environment.name == "Scripts"' not in source
    assert 'environment / "bin" / "python"' in source
    assert 'environment / "Scripts" / "python.exe"' in source
    assert callable(smoke_install_distribution.smoke_install)


# ---------------------------------------------------------------------------
# 11. run_container_security_scan.sh & install_container_runtime.sh hygiene
# ---------------------------------------------------------------------------


def test_container_security_scan_trap_ignores_cleanup_failure() -> None:
    text = (REPO_ROOT / "scripts/run_container_security_scan.sh").read_text(encoding="utf-8")
    assert (
        'trap \'docker volume rm --force "$TRIVY_CACHE" >/dev/null 2>&1 || true\' EXIT'
        in text
    )


def test_install_container_runtime_cleans_up_temp_files_when_curl_fails(tmp_path: Path) -> None:
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "id").write_text("#!/bin/bash\necho 0\n", encoding="utf-8")
    (shims / "id").chmod(0o755)
    (shims / "curl").write_text("#!/bin/bash\nexit 22\n", encoding="utf-8")
    (shims / "curl").chmod(0o755)

    apt_dir = tmp_path / "apt"
    (apt_dir / "sources.list.d").mkdir(parents=True)
    scratch_tmp = tmp_path / "tmp"
    scratch_tmp.mkdir()

    result = subprocess.run(
        [str(REPO_ROOT / "scripts/install_container_runtime.sh")],
        env={
            "PATH": f"{shims}:{os.environ['PATH']}",
            "TMPDIR": str(scratch_tmp),
            "SCRAPEYARD_RUNTIME_APT_DIR": str(apt_dir),
            "SCRAPEYARD_RUNTIME_DOCKER_DIR": str(tmp_path / "docker"),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 22
    assert list(scratch_tmp.iterdir()) == []
