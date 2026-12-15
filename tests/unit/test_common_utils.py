"""Tests for shared common helpers: time, run IDs, datetime formatting, and safe paths."""

from __future__ import annotations

import re
from datetime import datetime

import pytest

from scrapeyard.common.dt import fmt_dt, parse_dt
from scrapeyard.common.ids import generate_run_id
from scrapeyard.common.paths import safe_join, safe_path_part
from scrapeyard.common.time import utc_now

_RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{16}$")


def test_utc_now_returns_timezone_aware_datetime() -> None:
    value = utc_now()

    assert value.tzinfo is not None
    offset = value.utcoffset()
    assert offset is not None
    assert offset.total_seconds() == 0


def test_generate_run_id_format_and_uniqueness() -> None:
    ids = [generate_run_id() for _ in range(50)]

    assert all(_RUN_ID_RE.match(run_id) for run_id in ids)
    assert len(set(ids)) == 50


def test_dt_parse_and_format_helpers() -> None:
    assert parse_dt(None) is None
    assert fmt_dt(None) is None

    dt = datetime(2024, 1, 15, 10, 30, 0)
    assert parse_dt("2024-01-15T10:30:00") == dt
    assert fmt_dt(dt) == "2024-01-15T10:30:00"

    for original in ("2024-01-15T10:30:00", "2024-06-01T08:00:00+00:00"):
        assert fmt_dt(parse_dt(original)) == original

    parsed = parse_dt("2026-07-14T12:00:00Z")
    assert parsed is not None
    assert parsed.isoformat() == "2026-07-14T12:00:00+00:00"


def test_safe_path_part_accepts_regular_names() -> None:
    assert safe_path_part("demo-job_1.2") == "demo-job_1.2"


@pytest.mark.parametrize(
    "value",
    ["", "   ", ".", "..", "../x", "x/y", r"x\y", "x\x00y", "x\ny", "x\ty", "x\x7fy"],
)
def test_safe_path_part_rejects_unsafe_components(value: str) -> None:
    with pytest.raises(ValueError, match="Unsafe"):
        safe_path_part(value, label="project")


def test_safe_path_part_error_does_not_echo_rejected_value() -> None:
    with pytest.raises(ValueError) as exc_info:
        safe_path_part("secret-token\n", label="project")

    assert "secret-token" not in str(exc_info.value)


def test_safe_path_part_rejects_oversized_components() -> None:
    with pytest.raises(ValueError, match="at most 255 bytes"):
        safe_path_part("x" * 256, label="project")


def test_safe_join_validates_each_component(tmp_path) -> None:
    with pytest.raises(ValueError, match="Unsafe"):
        safe_join(tmp_path, "project", "../job")
