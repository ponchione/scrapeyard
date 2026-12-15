#!/usr/bin/env python3
"""Retain a scanned/qualified release; verify and load it for offline deployment."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(args, cwd=cwd, env=env, text=True).strip()


def inventory(directory: Path) -> dict[str, dict[str, str | int]]:
    files = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f"release contains a link or special file: {relative}")
        if relative == "manifest.json":
            continue
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256")
        files[relative] = {"sha256": digest.hexdigest(), "mode": stat.S_IMODE(mode)}
    return files


def archived_image_ids(archive: Path) -> set[str]:
    """Identifiers of the images `docker image save` wrote into *archive*.

    The classic image store identifies an image by its config's digest,
    which manifest.json names; the containerd store by its index entry's,
    which index.json lists. Both are returned.
    """
    identifiers: set[str] = set()
    try:
        with tarfile.open(archive) as stream:
            names = set(stream.getnames())
            if "manifest.json" not in names:
                raise ValueError("images.tar is not an image archive")
            manifest_file = stream.extractfile("manifest.json")
            if manifest_file is None:
                raise ValueError("images.tar is not an image archive")
            for entry in json.load(manifest_file):
                config = re.fullmatch(
                    r"(?:blobs/sha256/)?([a-f0-9]{64})(?:\.json)?", str(entry.get("Config"))
                )
                if config is not None:
                    identifiers.add(f"sha256:{config.group(1)}")
            index_file = stream.extractfile("index.json") if "index.json" in names else None
            if index_file is not None:
                for entry in json.load(index_file).get("manifests", []):
                    identifiers.add(str(entry.get("digest")))
    except (tarfile.TarError, json.JSONDecodeError, AttributeError, TypeError) as exc:
        raise ValueError(f"images.tar is not an image archive ({type(exc).__name__})") from None
    return identifiers


def verify(directory: Path) -> dict:
    manifest_path = directory / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("manifest must be a regular file")
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict) or manifest.get("format") != "scrapeyard-release-v1":
        raise ValueError("unsupported or incomplete release")
    if not re.fullmatch(r"[a-f0-9]{40}", manifest.get("revision", "")):
        raise ValueError("release source revision is missing")
    images = manifest.get("images", {})
    if set(images) != {"scrapeyard", "redis", "egress-probe"} or not all(
        re.fullmatch(r"sha256:[a-f0-9]{64}", value) for value in images.values()
    ):
        raise ValueError("release must identify all three immutable images")
    if manifest.get("files") != inventory(directory):
        raise ValueError("release checksum, file set, or permissions changed")
    overlay = json.loads((directory / "images.json").read_text())
    if overlay != {"services": {name: {"image": value} for name, value in images.items()}}:
        raise ValueError("release Compose images differ from the manifest")
    # File checksums only prove images.tar is unchanged since create, not that
    # docker image save included every manifest image; catch an incomplete
    # archive before a rehearsal or host load fails on it.
    archived = archived_image_ids(directory / "images.tar")
    for name, image in images.items():
        if image not in archived:
            raise ValueError(f"images.tar does not hold the {name} image {image}")
    return manifest


# The vulnerability report the scan of each image writes, in the order
# create passes the images to it.
SCAN_REPORTS = {
    "scrapeyard": "vulnerabilities.json",
    "redis": "vulnerabilities-dependency-1.json",
    "egress-probe": "vulnerabilities-dependency-2.json",
}


def verify_scanned(directory: Path, manifest: dict) -> None:
    """Require a vulnerability report naming each image the release ships.

    create runs the scanner of the revision it builds. Before TD-99 that
    scanner read only the application's image and passed over the others,
    so a release rebuilt from such a revision ships Redis and the egress
    probe unscanned. A rollback target may be one; a release to ship may not.
    """
    for name, report in SCAN_REPORTS.items():
        try:
            payload = json.loads((directory / "security-reports" / report).read_text())
        except (OSError, ValueError):
            raise ValueError(f"release holds no vulnerability report for its {name} image") from None
        metadata = payload.get("Metadata") if isinstance(payload, dict) else None
        scanned = {
            payload.get("ArtifactName") if isinstance(payload, dict) else None,
            metadata.get("ImageID") if isinstance(metadata, dict) else None,
        }
        if manifest["images"][name] not in scanned:
            raise ValueError(f"security-reports/{report} is not a scan of the {name} image")


def create(directory: Path, revision: str) -> None:
    revision = run("git", "rev-parse", "--verify", f"{revision}^{{commit}}", cwd=ROOT)
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.exists():
        raise ValueError("release destination already exists; keep previous releases intact")
    # Includes the image archive plus build/qualification headroom. Do not prune
    # other projects or a previous known-good release to make room.
    if shutil.disk_usage(directory.parent).free < 15 * 1024**3:
        raise ValueError("at least 15 GiB free disk is required to prepare a release")
    with tempfile.TemporaryDirectory(prefix=".release-", dir=directory.parent) as temporary:
        bundle = Path(temporary)
        source = bundle / "source"
        source.mkdir()
        archive = bundle / "source.tar"
        subprocess.run(
            ["git", "archive", "--format=tar", f"--output={archive}", revision],
            cwd=ROOT,
            check=True,
        )
        with tarfile.open(archive) as stream:
            # git archive comes from the explicitly selected local commit. Refuse
            # links/special entries so retained security mounts cannot escape it.
            for member in stream.getmembers():
                if (
                    not (member.isfile() or member.isdir())
                    or ".." in Path(member.name).parts
                    or member.name.startswith("/")
                ):
                    raise ValueError(f"unsafe source archive entry: {member.name}")
            stream.extractall(
                source, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {})
            )
        archive.unlink()
        # The existing qualification lane uses fixed fixture subnets. Refuse a
        # collision before building instead of disturbing another deployment.
        env = dict(
            os.environ,
            PYTHONDONTWRITEBYTECODE="1",
            SCRAPEYARD_API_CREDENTIALS="{}",
            SCRAPEYARD_ENCRYPTION_KEYS="{}",
            SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID="release",
        )
        config = json.loads(
            run(
                "docker",
                "compose",
                "-f",
                "docker-compose.yml",
                "-f",
                "docker-compose.smoke.yml",
                "config",
                "--format",
                "json",
                cwd=source,
                env=env,
            )
        )
        subnets = [
            ipaddress.ip_network(item["subnet"])
            for network in config["networks"].values()
            for item in network.get("ipam", {}).get("config", [])
            if "subnet" in item
        ]
        network_ids = run("docker", "network", "ls", "-q", cwd=source).split()
        networks = (
            json.loads(run("docker", "network", "inspect", *network_ids, cwd=source))
            if network_ids
            else []
        )
        for network in networks:
            for item in network.get("IPAM", {}).get("Config") or []:
                if item.get("Subnet") and any(
                    ipaddress.ip_network(item["Subnet"]).overlaps(subnet) for subnet in subnets
                ):
                    raise ValueError(
                        f"qualification subnet overlaps existing network {network['Name']}; use an isolated Docker host"
                    )
        # The temporary name is random letters, digits and underscores. Docker
        # refuses an image name with an underscore beside a hyphen, which one
        # name in twenty would give, so only the letters and digits are used.
        suffix = re.sub(r"[^a-z0-9]", "", bundle.name.removeprefix(".release-")) or "0"
        project = f"scrapeyard-release-{suffix}"
        tag = f"{project}-scrapeyard"
        # The placeholders above let Compose resolve image references; never retain
        # a rendered deployment environment or its secrets in the release bundle.
        production = json.loads(
            run(
                "docker",
                "compose",
                "-f",
                "docker-compose.yml",
                "config",
                "--format",
                "json",
                cwd=source,
                env=env,
            )
        )
        dependency_refs = {
            name: production["services"][name]["image"] for name in ("redis", "egress-probe")
        }
        prepull_refs = list(dependency_refs.values())
        fixture_image = config.get("services", {}).get("fixture", {}).get("image")
        if isinstance(fixture_image, str) and fixture_image and fixture_image not in prepull_refs:
            prepull_refs.append(fixture_image)
        scan_script = source / "scripts" / "run_container_security_scan.sh"
        if scan_script.is_file():
            for match in re.finditer(
                r'^(?:SYFT|TRIVY)_IMAGE="([^"]+)"$',
                scan_script.read_text(encoding="utf-8"),
                re.M,
            ):
                if match.group(1) not in prepull_refs:
                    prepull_refs.append(match.group(1))
        build_command = [
            "docker",
            "build",
            "--label",
            f"org.opencontainers.image.revision={revision}",
            "--tag",
            tag,
            ".",
        ]
        # Pull the pinned sidecar, fixture, and scanner images while building
        # the application image so security scanning and qualification start
        # without waiting on image downloads.
        with ThreadPoolExecutor(max_workers=len(prepull_refs) + 1) as pool:
            build_future = pool.submit(subprocess.run, build_command, cwd=source, check=True)
            pulls = [
                pool.submit(
                    subprocess.run,
                    ["docker", "pull", "--quiet", reference],
                    cwd=source,
                    check=True,
                )
                for reference in prepull_refs
            ]
            build_future.result()
            for future in pulls:
                future.result()
        image = run("docker", "image", "inspect", "--format", "{{.Id}}", tag, cwd=source)
        images = {"scrapeyard": image}
        for name, reference in dependency_refs.items():
            images[name] = run(
                "docker", "image", "inspect", "--format", "{{.Id}}", reference, cwd=source
            )
        # Root runs all three images on the host, so each passes the gate.
        # Keep security scanning and qualification sequential: running Trivy and
        # Syft's 4+ GiB image exports concurrently with qualification's SIGKILL
        # recovery loop saturates the Docker daemon and trips recovery timeouts.
        env["SCRAPEYARD_SECURITY_REPORT_DIR"] = str(bundle / "security-reports")
        subprocess.run(
            ["./scripts/run_container_security_scan.sh", *images.values()],
            cwd=source,
            env=env,
            check=True,
        )
        env.update(
            SCRAPEYARD_QUALIFICATION_PROJECT=project,
            SCRAPEYARD_QUALIFICATION_DIAGNOSTICS_DIR=str(bundle / "qualification-reports"),
        )
        subprocess.run(
            ["./scripts/run_release_qualification.sh", "--profile", "quick", "--no-build"],
            cwd=source,
            env=env,
            check=True,
        )
        if run("docker", "image", "inspect", "--format", "{{.Id}}", tag, cwd=source) != image:
            raise ValueError("application image changed during qualification")
        (bundle / "images.json").write_text(
            json.dumps(
                {"services": {name: {"image": value} for name, value in images.items()}}, indent=2
            )
            + "\n"
        )
        subprocess.run(
            ["docker", "image", "save", "--output", str(bundle / "images.tar"), *images.values()],
            cwd=source,
            check=True,
        )
        # Root deploys a release and runs it at every boot, so nothing in it
        # may be writable by anyone but its owner.
        for path in bundle.rglob("*"):
            mode = stat.S_IMODE(path.lstat().st_mode)
            if not path.is_symlink() and mode & 0o022:
                path.chmod(mode & ~0o022)
        manifest = {
            "format": "scrapeyard-release-v1",
            "revision": revision,
            "images": images,
            "files": inventory(bundle),
        }
        (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        # Written after the pass above, and a umask of 002 would leave it
        # group-writable.
        (bundle / "manifest.json").chmod(0o644)
        verify(bundle)
        bundle.rename(directory)
    print(f"Retained scanned and qualified release {revision}: {directory}")


def _images_present(directory: Path, image_ids: tuple[str, ...]) -> bool:
    for image in image_ids:
        try:
            loaded = run("docker", "image", "inspect", "--format", "{{.Id}}", image, cwd=directory)
        except subprocess.CalledProcessError:
            return False
        if loaded != image:
            return False
    return True


def load_images(directory: Path) -> None:
    manifest = verify(directory)
    expected = tuple(manifest["images"].values())
    # All three images are content-addressed sha256 IDs and the release
    # directory (including images.tar) was just verified against manifest.json.
    # Avoid re-streaming the multi-GiB tarball on restarts/rollbacks when the
    # local daemon already holds every exact image ID.
    if _images_present(directory, expected):
        print(f"Verified already-loaded release {manifest['revision']}")
        return
    subprocess.run(
        ["docker", "image", "load", "--input", str(directory / "images.tar")], check=True
    )
    for image in expected:
        try:
            loaded = run("docker", "image", "inspect", "--format", "{{.Id}}", image, cwd=directory)
        except subprocess.CalledProcessError:
            # The archive loaded, so the daemon gave its images other
            # identifiers than the daemon that built the release did.
            raise ValueError(
                f"the loaded archive holds no image {image}; an image's identifier depends "
                "on Docker's image store, so load a release where the store is the one it "
                "was built on (docs/DEPLOYMENT.md, Container runtime versions)"
            ) from None
        if loaded != image:
            raise ValueError("loaded image identity differs from the retained release")
    print(f"Verified and loaded release {manifest['revision']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "verify", "load"))
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--revision", default="HEAD", help="committed source to build (create only)"
    )
    parser.add_argument(
        "--scanned",
        action="store_true",
        help="also require a vulnerability report for each image (verify only)",
    )
    args = parser.parse_args()
    if args.scanned and args.action != "verify":
        parser.error("--scanned applies to verify only")
    directory = args.directory.resolve()
    try:
        if args.action == "create":
            create(directory, args.revision)
        elif args.action == "load":
            load_images(directory)
        else:
            manifest = verify(directory)
            if args.scanned:
                verify_scanned(directory, manifest)
            print(f"Verified release {manifest['revision']}")
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"release artifact: {exc}\n")


if __name__ == "__main__":
    main()
