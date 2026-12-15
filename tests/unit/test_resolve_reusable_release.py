from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import zstandard

from scripts import release_artifact, resolve_reusable_release

REV = "a" * 40
OTHER_REV = "b" * 40
VALID_DIGEST = "sha256:" + "1" * 64


def _make_classic_images_tar(path: Path, images: dict[str, str], *, store: str = "classic") -> None:
    hexes = [image.removeprefix("sha256:") for image in images.values()]
    if store == "classic":
        manifest = [{"Config": f"blobs/sha256/{value}", "Layers": []} for value in hexes]
        index = {"manifests": [{"digest": "sha256:" + "f" * 64}]}
    else:
        manifest = [{"Config": "blobs/sha256/" + "f" * 64, "Layers": []} for _ in hexes]
        index = {"manifests": [{"digest": f"sha256:{value}"} for value in hexes]}
    with tarfile.open(path, "w") as archive:
        for name, payload in (("index.json", index), ("manifest.json", manifest)):
            data = json.dumps(payload).encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def _make_release_zip(
    tmp_path: Path,
    *,
    revision: str = REV,
    manifest_revision: str | None = None,
    include_scans: bool = True,
    store: str = "classic",
    tar_uid: int = 0,
    tar_mode: int = 0o644,
    corrupt_checksum: bool = False,
    extra_zip_entry: str | None = None,
) -> tuple[Path, str]:
    release_dir = tmp_path / f"scrapeyard-release-{revision}"
    (release_dir / "security-reports").mkdir(parents=True)
    images = {
        "scrapeyard": "sha256:" + "c" * 64,
        "redis": "sha256:" + "d" * 64,
        "egress-probe": "sha256:" + "e" * 64,
    }
    _make_classic_images_tar(release_dir / "images.tar", images, store=store)
    (release_dir / "images.json").write_text(
        json.dumps({"services": {name: {"image": val} for name, val in images.items()}}),
        encoding="utf-8",
    )
    if include_scans:
        for name, filename in release_artifact.SCAN_REPORTS.items():
            (release_dir / "security-reports" / filename).write_text(
                json.dumps({"ArtifactName": images[name], "Results": []}),
                encoding="utf-8",
            )
    manifest = {
        "format": "scrapeyard-release-v1",
        "revision": manifest_revision or revision,
        "images": images,
        "files": release_artifact.inventory(release_dir),
    }
    (release_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    raw_tar = tmp_path / f"scrapeyard-release-{revision}.tar"
    with tarfile.open(raw_tar, "w") as tf:
        for item in sorted([release_dir, *release_dir.rglob("*")]):
            rel = item.relative_to(tmp_path).as_posix()
            info = tf.gettarinfo(str(item), arcname=rel)
            info.uid = tar_uid
            info.gid = tar_uid
            info.uname = ""
            info.gname = ""
            info.mode = 0o755 if item.is_dir() else tar_mode
            if item.is_file():
                with item.open("rb") as fh:
                    tf.addfile(info, fh)
            else:
                tf.addfile(info)

    archive_zst = tmp_path / f"scrapeyard-release-{revision}.tar.zst"
    archive_zst.write_bytes(zstandard.ZstdCompressor().compress(raw_tar.read_bytes()))
    archive_sha = hashlib.sha256(archive_zst.read_bytes()).hexdigest()
    if corrupt_checksum:
        archive_sha = "0" * 64
    checksum_path = tmp_path / f"scrapeyard-release-{revision}.tar.zst.sha256"
    checksum_path.write_text(f"{archive_sha}  {archive_zst.name}\n", encoding="utf-8")

    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(archive_zst, arcname=archive_zst.name)
        zf.write(checksum_path, arcname=checksum_path.name)
        if extra_zip_entry:
            zf.writestr(extra_zip_entry, "unexpected")
    zip_digest = f"sha256:{hashlib.sha256(zip_path.read_bytes()).hexdigest()}"
    return zip_path, zip_digest


def test_find_reusable_release_matches_verified_main_dispatch_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolve_reusable_release, "_is_ancestor", lambda rev, ref: True)

    def fake_api(endpoint: str) -> dict[str, Any]:
        if "/runs?" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "id": 100,
                        "path": ".github/workflows/other.yml",
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "conclusion": "success",
                    },
                    {
                        "id": 101,
                        "path": resolve_reusable_release.WORKFLOW_PATH,
                        "event": "pull_request",
                        "head_branch": "main",
                        "conclusion": "success",
                    },
                    {
                        "id": 102,
                        "path": resolve_reusable_release.WORKFLOW_PATH,
                        "event": "workflow_dispatch",
                        "head_branch": "feature",
                        "conclusion": "success",
                    },
                    {
                        "id": 103,
                        "path": resolve_reusable_release.WORKFLOW_PATH,
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "conclusion": "success",
                    },
                ]
            }
        if "/runs/103/artifacts" in endpoint:
            return {
                "artifacts": [
                    {
                        "id": 555,
                        "name": "deployment-rehearsal-1",
                        "expired": False,
                        "digest": VALID_DIGEST,
                    },
                    {
                        "id": 777,
                        "name": f"scrapeyard-release-{REV}",
                        "expired": False,
                        "digest": VALID_DIGEST,
                    },
                ]
            }
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    monkeypatch.setattr(resolve_reusable_release, "_gh_api_json", fake_api)

    result = resolve_reusable_release.find_reusable_release(repo="org/repo", revision=REV)

    assert result["reusable"] is True
    assert result["run_id"] == 103
    assert result["artifact_id"] == 777
    assert result["digest"] == VALID_DIGEST


@pytest.mark.parametrize(
    ("ancestor", "artifacts"),
    [
        (False, []),
        (
            True,
            [{"id": 1, "name": f"scrapeyard-release-{REV}", "expired": True, "digest": VALID_DIGEST}],
        ),
        (
            True,
            [{"id": 1, "name": f"scrapeyard-release-{REV}", "expired": False, "digest": ""}],
        ),
        (
            True,
            [
                {"id": 1, "name": f"scrapeyard-release-{REV}", "expired": False, "digest": VALID_DIGEST},
                {"id": 2, "name": f"scrapeyard-release-{OTHER_REV}", "expired": False, "digest": VALID_DIGEST},
            ],
        ),
    ],
)
def test_find_reusable_release_refuses_invalid_or_untrusted_candidates(
    monkeypatch: pytest.MonkeyPatch,
    ancestor: bool,
    artifacts: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(resolve_reusable_release, "_is_ancestor", lambda rev, ref: ancestor)

    def fake_api(endpoint: str) -> dict[str, Any]:
        if "/runs?" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "id": 200,
                        "path": resolve_reusable_release.WORKFLOW_PATH,
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "conclusion": "success",
                    }
                ]
            }
        return {"artifacts": artifacts}

    monkeypatch.setattr(resolve_reusable_release, "_gh_api_json", fake_api)

    result = resolve_reusable_release.find_reusable_release(repo="org/repo", revision=REV)
    assert result["reusable"] is False


def test_fetch_and_verify_release_succeeds_for_valid_scanned_classic_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    zip_path, zip_digest = _make_release_zip(build_dir)
    monkeypatch.setattr(
        resolve_reusable_release,
        "_gh_api_download",
        lambda _endpoint, dest: dest.write_bytes(zip_path.read_bytes()),
    )

    assert (
        resolve_reusable_release.fetch_and_verify_release(
            repo="org/repo",
            revision=REV,
            artifact_id=777,
            digest=zip_digest,
            verify_only=True,
        )
        is None
    )

    out = tmp_path / "out"
    saved = resolve_reusable_release.fetch_and_verify_release(
        repo="org/repo",
        revision=REV,
        artifact_id=777,
        digest=zip_digest,
        output_dir=out,
        archive_only=True,
    )
    assert saved == out / f"scrapeyard-release-{REV}.tar.zst"
    assert saved.is_file()
    assert (out / f"scrapeyard-release-{REV}.tar.zst.sha256").is_file()


@pytest.mark.parametrize(
    ("kwargs", "override_digest", "match"),
    [
        ({}, "sha256:" + "9" * 64, "does not match recorded"),
        ({"corrupt_checksum": True}, None, "failed its SHA-256 checksum"),
        ({"extra_zip_entry": "evil.txt"}, None, "unexpected release zip contents"),
        ({"include_scans": False}, None, "no vulnerability report"),
        ({"store": "containerd"}, None, "classic image store ID"),
        ({"manifest_revision": OTHER_REV}, None, "does not match"),
        ({"tar_uid": 1000}, None, "not root-owned"),
        ({"tar_mode": 0o664}, None, "group/world-writable"),
    ],
)
def test_fetch_and_verify_release_rejects_tampered_or_incompatible_archives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    override_digest: str | None,
    match: str,
) -> None:
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    zip_path, zip_digest = _make_release_zip(build_dir, **kwargs)
    monkeypatch.setattr(
        resolve_reusable_release,
        "_gh_api_download",
        lambda _endpoint, dest: dest.write_bytes(zip_path.read_bytes()),
    )

    with pytest.raises(ValueError, match=match):
        resolve_reusable_release.fetch_and_verify_release(
            repo="org/repo",
            revision=REV,
            artifact_id=777,
            digest=override_digest or zip_digest,
            verify_only=True,
        )
