#!/usr/bin/env python3
"""Locate and verify a reusable main workflow_dispatch release artifact."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import release_artifact  # noqa: E402

WORKFLOW_PATH = ".github/workflows/release-rehearsal.yml"
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
RELEASE_ARTIFACT_RE = re.compile(r"^scrapeyard-release-[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _gh_api_json(endpoint: str) -> dict[str, Any]:
    raw = subprocess.check_output(["gh", "api", endpoint], text=True)
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError(f"unexpected GitHub API payload for {endpoint}")
    return payload


def _gh_api_download(endpoint: str, destination: Path) -> None:
    with destination.open("wb") as stream:
        subprocess.run(["gh", "api", endpoint], stdout=stream, check=True)


def _is_ancestor(revision: str, main_ref: str, *, cwd: Path = ROOT) -> bool:
    completed = subprocess.run(
        ["git", "merge-base", "--is-ancestor", revision, main_ref],
        cwd=cwd,
        check=False,
    )
    return completed.returncode == 0


def find_reusable_release(
    *,
    repo: str,
    revision: str,
    workflow: str = WORKFLOW_PATH,
    branch: str = "main",
    main_ref: str = "origin/main",
    per_page: int = 30,
) -> dict[str, Any]:
    """Find a verified workflow_dispatch artifact on main matching *revision*.

    Mirrors scripts/deploy_production.sh's provenance checks:
    - Workflow path is .github/workflows/release-rehearsal.yml
    - Event is workflow_dispatch, branch is main, conclusion is success
    - Run has exactly one release artifact named scrapeyard-release-<40-hex-sha>
    - Artifact is non-expired with a recorded sha256:<64-hex> digest
    - Revision is an ancestor of origin/main
    """
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid repository: {repo}")
    if not SHA40_RE.fullmatch(revision):
        raise ValueError(f"revision must be a 40-char lowercase commit SHA: {revision}")
    if not _is_ancestor(revision, main_ref):
        return {"reusable": False, "reason": f"{revision} is not an ancestor of {main_ref}"}

    workflow_file = Path(workflow).name
    runs_endpoint = (
        f"repos/{repo}/actions/workflows/{workflow_file}/runs"
        f"?event=workflow_dispatch&branch={branch}&status=success&per_page={per_page}"
    )
    try:
        runs_payload = _gh_api_json(runs_endpoint)
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        return {"reusable": False, "reason": f"failed to list workflow runs: {exc}"}

    expected_name = f"scrapeyard-release-{revision}"
    for run_item in runs_payload.get("workflow_runs") or []:
        if not isinstance(run_item, dict):
            continue
        if (
            run_item.get("path") != workflow
            or run_item.get("event") != "workflow_dispatch"
            or run_item.get("head_branch") != branch
            or run_item.get("conclusion") != "success"
        ):
            continue
        run_id = run_item.get("id")
        if not isinstance(run_id, int):
            continue
        try:
            artifacts_payload = _gh_api_json(
                f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
            )
        except (subprocess.CalledProcessError, OSError, ValueError):
            continue
        release_artifacts = [
            item
            for item in (artifacts_payload.get("artifacts") or [])
            if isinstance(item, dict) and RELEASE_ARTIFACT_RE.fullmatch(str(item.get("name", "")))
        ]
        if len(release_artifacts) != 1:
            continue
        artifact = release_artifacts[0]
        if artifact.get("name") != expected_name:
            continue
        if artifact.get("expired") is not False:
            continue
        digest = str(artifact.get("digest") or "")
        artifact_id = artifact.get("id")
        if not isinstance(artifact_id, int) or not SHA256_DIGEST_RE.fullmatch(digest):
            continue
        return {
            "reusable": True,
            "run_id": run_id,
            "artifact_id": artifact_id,
            "artifact_name": expected_name,
            "digest": digest,
            "reason": f"matched workflow_dispatch run {run_id} on {branch}",
        }

    return {
        "reusable": False,
        "reason": f"no non-expired main workflow_dispatch release artifact for {revision}",
    }


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _classic_image_ids(archive: Path) -> set[str]:
    """Return classic-store config digests listed in images.tar manifest.json."""
    identifiers: set[str] = set()
    try:
        with tarfile.open(archive) as stream:
            manifest_file = stream.extractfile("manifest.json")
            if manifest_file is None:
                raise ValueError("images.tar has no manifest.json")
            for entry in json.load(manifest_file):
                config = re.fullmatch(
                    r"(?:blobs/sha256/)?([a-f0-9]{64})(?:\.json)?",
                    str(entry.get("Config")),
                )
                if config is not None:
                    identifiers.add(f"sha256:{config.group(1)}")
    except (KeyError, tarfile.TarError, json.JSONDecodeError, AttributeError, TypeError) as exc:
        raise ValueError(f"images.tar is not a classic image archive ({type(exc).__name__})") from None
    return identifiers


@contextlib.contextmanager
def _open_zstd_stream(archive: Path) -> Iterator[IO[bytes]]:
    """Stream decompressed bytes from a .tar.zst file using zstd CLI or Python bindings."""
    zstd_cli = shutil.which("zstd")
    if zstd_cli is not None:
        proc = subprocess.Popen(
            [zstd_cli, "-dc", str(archive)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None and proc.stderr is not None
        try:
            yield proc.stdout
        finally:
            proc.stdout.close()
            stderr_bytes = proc.stderr.read()
            proc.stderr.close()
            returncode = proc.wait()
        if returncode != 0:
            raise ValueError(
                f"zstd decompression failed: {stderr_bytes.decode(errors='replace').strip()}"
            )
        return

    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ModuleNotFoundError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        with stdlib_zstd.open(archive, "rb") as stream:
            yield stream
        return

    try:
        zstandard = importlib.import_module("zstandard")
    except ModuleNotFoundError:
        zstandard = None
    if zstandard is not None:
        dctx = zstandard.ZstdDecompressor()
        with archive.open("rb") as raw, dctx.stream_reader(raw) as reader:
            yield reader
        return

    raise ValueError("zstd decompression requires the zstd CLI or Python zstd support")


def _extract_and_check_archive(archive: Path, destination: Path, revision: str) -> Path:
    """Extract a .tar.zst release while enforcing root ownership and safe permissions."""
    prefix = f"scrapeyard-release-{revision}"
    with _open_zstd_stream(archive) as raw_stream, tarfile.open(
        fileobj=raw_stream, mode="r|"
    ) as stream:
        for member in stream:
            parts = Path(member.name).parts
            if (
                not (member.isfile() or member.isdir())
                or not parts
                or member.name.startswith("/")
                or ".." in parts
                or parts[0] != prefix
            ):
                raise ValueError(f"unsafe release archive entry: {member.name}")
            if member.uid != 0 or member.gid != 0:
                raise ValueError(
                    f"release archive entry is not root-owned ({member.uid}:{member.gid}): {member.name}"
                )
            if member.mode & 0o022:
                raise ValueError(
                    f"release archive entry is group/world-writable ({oct(member.mode)}): {member.name}"
                )
            target = destination.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = stream.extractfile(member)
                if extracted is None:
                    raise ValueError(f"could not read release archive entry: {member.name}")
                with target.open("wb") as out:
                    shutil.copyfileobj(extracted, out, length=1024 * 1024)
                target.chmod(member.mode & 0o777)
    return destination / prefix


def _parse_sha256_file(checksum_path: Path, expected_filename: str) -> str:
    lines = [line.strip() for line in checksum_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) != 1:
        raise ValueError("checksum file must contain exactly one entry")
    match = re.fullmatch(r"([0-9a-f]{64})\s+(.+)", lines[0])
    if match is None:
        raise ValueError("checksum file is malformed")
    expected_hex, filename = match.group(1), match.group(2)
    if filename != expected_filename:
        raise ValueError(f"checksum names {filename}, expected {expected_filename}")
    return expected_hex


def fetch_and_verify_release(
    *,
    repo: str,
    revision: str,
    artifact_id: int,
    digest: str,
    output_dir: Path | None = None,
    archive_only: bool = False,
    verify_only: bool = False,
) -> Path | None:
    """Download a GitHub release artifact zip, verify digest/checksums, and optionally verify contents."""
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid repository: {repo}")
    if not SHA40_RE.fullmatch(revision):
        raise ValueError(f"invalid revision: {revision}")
    if not SHA256_DIGEST_RE.fullmatch(digest):
        raise ValueError(f"invalid GitHub artifact digest: {digest}")
    if archive_only and verify_only:
        raise ValueError("--archive-only and --verify-only cannot be combined")
    if not verify_only and output_dir is None:
        raise ValueError("--output-dir is required unless --verify-only is set")

    archive_name = f"scrapeyard-release-{revision}.tar.zst"
    checksum_name = f"{archive_name}.sha256"
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
    scratch_parent = output_dir if output_dir is not None else None

    with tempfile.TemporaryDirectory(prefix=".reusable-release-", dir=scratch_parent) as temporary:
        work = Path(temporary)
        zip_path = work / "artifact.zip"
        _gh_api_download(f"repos/{repo}/actions/artifacts/{artifact_id}/zip", zip_path)
        actual_digest = f"sha256:{_file_sha256(zip_path)}"
        if actual_digest != digest:
            raise ValueError(
                f"downloaded artifact digest {actual_digest} does not match recorded {digest}"
            )

        stage = work / "stage"
        stage.mkdir()
        with zipfile.ZipFile(zip_path) as zf:
            names = {info.filename for info in zf.infolist()}
            if names != {archive_name, checksum_name}:
                raise ValueError(f"unexpected release zip contents: {sorted(names)}")
            for info in zf.infolist():
                if info.is_dir() or "/" in info.filename or "\\" in info.filename:
                    raise ValueError(f"unsafe release zip entry: {info.filename}")
                with zf.open(info) as src, (stage / info.filename).open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
        zip_path.unlink()

        archive_path = stage / archive_name
        checksum_path = stage / checksum_name
        expected_archive_sha = _parse_sha256_file(checksum_path, archive_name)
        if _file_sha256(archive_path) != expected_archive_sha:
            raise ValueError(f"{archive_name} failed its SHA-256 checksum")

        if not archive_only:
            unpacked_root = work / "unpacked"
            unpacked_root.mkdir()
            release_dir = _extract_and_check_archive(archive_path, unpacked_root, revision)
            manifest = release_artifact.verify(release_dir)
            if manifest.get("revision") != revision:
                raise ValueError(
                    f"release manifest revision {manifest.get('revision')} does not match {revision}"
                )
            release_artifact.verify_scanned(release_dir, manifest)
            classic_ids = _classic_image_ids(release_dir / "images.tar")
            for name, image_id in manifest["images"].items():
                if image_id not in classic_ids:
                    raise ValueError(
                        f"release {name} image {image_id} is not stored with a classic image store ID"
                    )

        if verify_only:
            return None

        assert output_dir is not None
        final_archive = output_dir / archive_name
        final_checksum = output_dir / checksum_name
        archive_path.replace(final_archive)
        checksum_path.replace(final_checksum)
        return final_archive


def _write_github_output(path: Path, values: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for key, value in values.items():
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif value is None:
                rendered = ""
            else:
                rendered = str(value).replace("\n", " ")
            stream.write(f"{key}={rendered}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    find_parser = subparsers.add_parser("find", help="Find a reusable main release artifact")
    find_parser.add_argument("--repo", required=True)
    find_parser.add_argument("--revision", required=True)
    find_parser.add_argument("--workflow", default=WORKFLOW_PATH)
    find_parser.add_argument("--branch", default="main")
    find_parser.add_argument("--main-ref", default="origin/main")
    find_parser.add_argument("--per-page", type=int, default=30)
    find_parser.add_argument("--github-output", type=Path, default=None)

    fetch_parser = subparsers.add_parser("fetch", help="Download and verify a release artifact")
    fetch_parser.add_argument("--repo", required=True)
    fetch_parser.add_argument("--revision", required=True)
    fetch_parser.add_argument("--artifact-id", type=int, required=True)
    fetch_parser.add_argument("--digest", required=True)
    fetch_parser.add_argument("--output-dir", type=Path, default=None)
    fetch_parser.add_argument("--archive-only", action="store_true")
    fetch_parser.add_argument("--verify-only", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "find":
            result = find_reusable_release(
                repo=args.repo,
                revision=args.revision,
                workflow=args.workflow,
                branch=args.branch,
                main_ref=args.main_ref,
                per_page=args.per_page,
            )
            if args.github_output is not None:
                _write_github_output(
                    args.github_output,
                    {
                        "previous_reusable": result["reusable"],
                        "previous_run_id": result.get("run_id", ""),
                        "previous_artifact_id": result.get("artifact_id", ""),
                        "previous_artifact_digest": result.get("digest", ""),
                    },
                )
            print(json.dumps(result))
            return 0

        fetch_and_verify_release(
            repo=args.repo,
            revision=args.revision,
            artifact_id=args.artifact_id,
            digest=args.digest,
            output_dir=args.output_dir,
            archive_only=args.archive_only,
            verify_only=args.verify_only,
        )
        print(f"Verified reusable release artifact for {args.revision} (artifact {args.artifact_id})")
        return 0
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(f"resolve_reusable_release: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
