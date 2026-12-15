from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from tests.smoke import verify_confinement

_CONFINED_ANSWERS: dict[str, dict[str, object]] = {
    "container": {
        "TCP socket, 32-bit entry": "accepted",
        "AF_ALG socket": "EPERM",
        "AF_VSOCK socket": "EPERM",
        "AF_ALG socket, 32-bit entry": "EACCES",
        "AF_VSOCK socket, 32-bit entry": "EACCES",
    },
    "own_namespaces": {
        "own user and network namespace": "accepted",
        "holds CAP_NET_ADMIN and CAP_NET_RAW there": True,
        "packet socket": "EACCES",
        "packet socket, 32-bit entry": "EACCES",
        "raw IP socket": "EPERM",
        "netfilter: create a table": "EPERM",
        "route netlink: create a link": "EPERM",
        "traffic control: add a queueing discipline": "EPERM",
        "raise the loopback interface": "EPERM",
        "route netlink: list the links": "accepted",
        "chroot": "accepted",
    },
}
_UNCONFINED_ANSWERS: dict[str, dict[str, object]] = {
    "container": {
        **_CONFINED_ANSWERS["container"],
        "AF_ALG socket, 32-bit entry": "accepted",
        "AF_VSOCK socket, 32-bit entry": "EAFNOSUPPORT",
    },
    "own_namespaces": {
        name: True if answer is True else "accepted"
        for name, answer in _CONFINED_ANSWERS["own_namespaces"].items()
    },
}


@pytest.mark.parametrize(
    ("arguments", "base", "where", "answers", "status"),
    [
        ([], _CONFINED_ANSWERS, "container", {}, 0),
        # AppArmor let a family through the entry the seccomp filter cannot read.
        ([], _CONFINED_ANSWERS, "container", {"AF_VSOCK socket, 32-bit entry": "accepted"}, 1),
        ([], _CONFINED_ANSWERS, "container", {"AF_ALG socket, 32-bit entry": "EAFNOSUPPORT"}, 1),
        # On a kernel without the 32-bit entry every refusal would be the entry's.
        ([], _CONFINED_ANSWERS, "container", {"TCP socket, 32-bit entry": "ENOSYS"}, 1),
        ([], _CONFINED_ANSWERS, "container", {"an attempt nobody judges": "accepted"}, 1),
        # Each thing a network namespace of the process's own must not give it.
        ([], _CONFINED_ANSWERS, "own_namespaces", {"packet socket": "accepted"}, 1),
        ([], _CONFINED_ANSWERS, "own_namespaces", {"packet socket, 32-bit entry": "accepted"}, 1),
        ([], _CONFINED_ANSWERS, "own_namespaces", {"raw IP socket": "accepted"}, 1),
        ([], _CONFINED_ANSWERS, "own_namespaces", {"netfilter: create a table": "accepted"}, 1),
        ([], _CONFINED_ANSWERS, "own_namespaces", {"route netlink: create a link": "EOPNOTSUPP"}, 1),
        ([], _CONFINED_ANSWERS, "own_namespaces", {"raise the loopback interface": "accepted"}, 1),
        (
            [],
            _CONFINED_ANSWERS,
            "own_namespaces",
            {"traffic control: add a queueing discipline": "accepted"},
            1,
        ),
        # A host that gives the namespace no capability refuses for its own
        # reasons, and one that cannot make the namespace tried nothing.
        (
            [],
            _CONFINED_ANSWERS,
            "own_namespaces",
            {"holds CAP_NET_ADMIN and CAP_NET_RAW there": False},
            1,
        ),
        ([], {**_CONFINED_ANSWERS, "own_namespaces": {}}, "own_namespaces",
         {"own user and network namespace": "EPERM"}, 1),
        # What the browsers' sandboxes need there must not be refused with the rest.
        ([], _CONFINED_ANSWERS, "own_namespaces", {"chroot": "EPERM"}, 1),
        ([], _CONFINED_ANSWERS, "own_namespaces", {"route netlink: list the links": "EPERM"}, 1),
        # Under the control profile a refusal means the check proves nothing.
        (["--control"], _CONFINED_ANSWERS, "container", {}, 1),
        (["--control"], _UNCONFINED_ANSWERS, "container", {}, 0),
        (["--control"], _UNCONFINED_ANSWERS, "own_namespaces", {"raw IP socket": "EPERM"}, 1),
        (["--control"], _UNCONFINED_ANSWERS, "own_namespaces",
         {"route netlink: create a link": "EOPNOTSUPP"}, 0),
        (["--report"], _UNCONFINED_ANSWERS, "container", {}, 0),
    ],
)
def test_confinement_check_judges_what_the_container_answered(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    base: dict[str, dict[str, object]],
    where: str,
    answers: dict[str, object],
    status: int,
) -> None:
    seen = {**base, where: {**base[where], **answers}}
    monkeypatch.setattr(verify_confinement.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(verify_confinement, "Entry32", lambda: None)
    monkeypatch.setattr(verify_confinement, "in_the_container", lambda _entry: seen["container"])
    monkeypatch.setattr(
        verify_confinement, "in_own_namespaces", lambda _entry: seen["own_namespaces"]
    )

    assert verify_confinement.main(arguments) == status


def _run_secret_names_step(
    tmp_path: Path, *, check: bool = True, **settings: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the wrapper's secret-name step on its own, as root's shell would."""
    text = Path("security/deploy-secure-compose.sh").read_text(encoding="utf-8")
    start = text.index("allowed_names=$(")
    step = text[start : text.index("\nfi\n", text.index("if ((${#secret_names[@]}", start)) + 4]
    lock_dir = tmp_path / "lock"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    done = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'fail() { echo "$*" >&2; exit 2; }\n' + step + 'printf %s "${COMPOSE_FILE:-}"',
        ],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "LOCK_DIR": str(lock_dir), **settings},
        capture_output=True,
        text=True,
        check=check,
    )
    return done, lock_dir / "secret-names.compose.yml"


_ALLOWLIST = (
    '{"eyebox":["SCRAPEYARD_SECRET_PROXY_URL","SCRAPEYARD_SECRET_UNDEFINED"],'
    '"*":["SCRAPEYARD_SECRET_WEBHOOK_AUTH"]}'
)


@pytest.mark.parametrize(
    "compose_file", [None, "/srv/releases/r1/source/docker-compose.yml:/srv/releases/r1/images.json"]
)
def test_secure_compose_deployment_hands_allowed_secret_names_to_compose_without_values(
    tmp_path: Path, compose_file: str | None
) -> None:
    settings = {
        "SCRAPEYARD_SECRET_PROXY_URL": "http://user:value-one@203.0.113.9:8080",
        "SCRAPEYARD_SECRET_WEBHOOK_AUTH": "Bearer value-two",
        # Defined, and no project may name it.
        "SCRAPEYARD_SECRET_UNUSED": "value-three",
        # Names, passed by the Compose file itself, and no reference target.
        "SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST": _ALLOWLIST,
        "SCRAPEYARD_SECRETS_FILE": "value-four",
        "SCRAPEYARD_API_CREDENTIALS": "value-five",
        **({"COMPOSE_FILE": compose_file} if compose_file else {}),
    }

    done, names = _run_secret_names_step(tmp_path, **settings)

    assert done.stdout == f"{compose_file or 'docker-compose.yml'}:{names}"
    written = names.read_text(encoding="utf-8")
    assert "value" not in written
    environment = yaml.safe_load(written)["services"]["scrapeyard"]["environment"]
    assert sorted(environment) == ["SCRAPEYARD_SECRET_PROXY_URL", "SCRAPEYARD_SECRET_WEBHOOK_AUTH"]
    assert names.stat().st_mode & 0o777 == 0o600


def test_secure_compose_deployment_keeps_compose_s_own_override_file(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.override.yml").write_text("services: {}\n")

    done, names = _run_secret_names_step(
        tmp_path,
        SCRAPEYARD_SECRET_PROXY_URL="http://user:value-one@203.0.113.9:8080",
        SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST=_ALLOWLIST,
    )

    assert done.stdout == f"docker-compose.yml:docker-compose.override.yml:{names}"


@pytest.mark.parametrize(
    "settings",
    [
        {"SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST": "{}", "COMPOSE_FILE": "a.yml:b.json"},
        # Defined secrets that no project may name.
        {"SCRAPEYARD_SECRET_PROXY_URL": "http://u:p@203.0.113.9:8080", "COMPOSE_FILE": "a.yml:b.json"},
    ],
)
def test_secure_compose_deployment_without_allowed_secrets_leaves_compose_files_alone(
    tmp_path: Path, settings: dict[str, str]
) -> None:
    done, names = _run_secret_names_step(tmp_path, **settings)

    assert done.stdout == "a.yml:b.json"
    assert not names.exists()


def test_secure_compose_deployment_refuses_compose_files_it_would_drop(tmp_path: Path) -> None:
    (tmp_path / "compose.override.yaml").write_text("services: {}\n")

    done, _names = _run_secret_names_step(
        tmp_path,
        check=False,
        SCRAPEYARD_SECRET_PROXY_URL="http://user:value-one@203.0.113.9:8080",
        SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST=_ALLOWLIST,
    )

    assert done.returncode == 2
    assert "compose.override.yaml is here" in done.stderr


def test_secure_compose_deployment_reads_a_blank_allowlist_as_empty(tmp_path: Path) -> None:
    done, names = _run_secret_names_step(
        tmp_path,
        SCRAPEYARD_SECRET_PROXY_URL="http://user:value-one@203.0.113.9:8080",
        SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST="   ",
        COMPOSE_FILE="a.yml",
    )

    assert done.stdout == "a.yml"
    assert not names.exists()


def test_secure_compose_deployment_refuses_an_allowlist_it_cannot_read(tmp_path: Path) -> None:
    done, names = _run_secret_names_step(
        tmp_path,
        check=False,
        SCRAPEYARD_SECRET_PROXY_URL="http://u:p@203.0.113.9:8080",
        SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST='["SCRAPEYARD_SECRET_PROXY_URL"]',
    )

    assert done.returncode == 2
    assert "allowlist could not be read" in done.stderr
    assert not names.exists()
