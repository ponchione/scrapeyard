"""SQLite-backed implementation of the JobStore interface."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import aiosqlite

from scrapeyard.common.yaml import load_yaml_mapping
from scrapeyard.storage.database import db_transaction, get_db
from scrapeyard.storage.job_lifecycle import _JobLifecycleMixin, sha256_text
from scrapeyard.storage.job_maintenance import _JobMaintenanceMixin
from scrapeyard.storage.job_recovery import _JobRecoveryMixin
from scrapeyard.storage.job_runs import RunStateCache, _JobRunsMixin
from scrapeyard.storage.secret_envelope import reveal_text
from scrapeyard.storage.types import (
    AdmissionCapacityError as AdmissionCapacityError,
    DuplicateJobError as DuplicateJobError,
    is_duplicate_job_integrity_error as is_duplicate_job_integrity_error,
)

__all__ = [
    "AdmissionCapacityError",
    "DuplicateJobError",
    "SQLiteJobStore",
    "is_duplicate_job_integrity_error",
]


def _reveal_verified(value: str, *, purpose: str, expected_hash: str) -> str | None:
    """Decrypt a stored config and return it only if it hashes to *expected_hash*."""
    config_yaml = reveal_text(value, purpose=purpose)
    if sha256_text(config_yaml) != expected_hash:
        return None
    return config_yaml


def _reveal_verified_identity(
    value: str,
    *,
    purpose: str,
    expected_hash: str,
    cached_identity: tuple[object, object] | None,
) -> tuple[object, object] | None:
    config_yaml = _reveal_verified(value, purpose=purpose, expected_hash=expected_hash)
    if config_yaml is None:
        return None
    if cached_identity is not None:
        return cached_identity
    config = load_yaml_mapping(config_yaml)
    return (config.get("project"), config.get("name"))


class SQLiteJobStore(
    _JobLifecycleMixin,
    _JobMaintenanceMixin,
    _JobRunsMixin,
    _JobRecoveryMixin,
):
    """SQLite implementation of :class:`~scrapeyard.storage.protocols.JobStore`."""

    def __init__(self) -> None:
        self._run_state_cache = RunStateCache()
        self._verified_job_configs: OrderedDict[str, tuple[str, str, str | None]] = OrderedDict()

    @asynccontextmanager
    async def _read_db(self) -> AsyncIterator[aiosqlite.Connection]:
        async with get_db("jobs.db", readonly=True) as db:
            yield db

    @asynccontextmanager
    async def _write_tx(
        self, *, immediate: bool = False
    ) -> AsyncIterator[aiosqlite.Connection]:
        async with get_db("jobs.db") as db, db_transaction(db, immediate=immediate):
            yield db

    @staticmethod
    def _reveal_verified(value: str, *, purpose: str, expected_hash: str) -> str | None:
        return _reveal_verified(value, purpose=purpose, expected_hash=expected_hash)

    @staticmethod
    def _reveal_verified_identity(
        value: str,
        *,
        purpose: str,
        expected_hash: str,
        cached_identity: tuple[object, object] | None,
    ) -> tuple[object, object] | None:
        return _reveal_verified_identity(
            value,
            purpose=purpose,
            expected_hash=expected_hash,
            cached_identity=cached_identity,
        )
