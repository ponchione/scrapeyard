"""SQLite-backed implementation of the JobStore interface."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import aiosqlite

from scrapeyard.storage.database import db_transaction, get_db
from scrapeyard.storage.job_lifecycle import _JobLifecycleMixin
from scrapeyard.storage.job_maintenance import _JobMaintenanceMixin
from scrapeyard.storage.job_recovery import _JobRecoveryMixin
from scrapeyard.storage.job_runs import _JobRunsMixin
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


class SQLiteJobStore(
    _JobLifecycleMixin,
    _JobMaintenanceMixin,
    _JobRunsMixin,
    _JobRecoveryMixin,
):
    """SQLite implementation of :class:`~scrapeyard.storage.protocols.JobStore`."""

    def __init__(self) -> None:
        self._verified_runs = OrderedDict()
        self._verified_job_configs = OrderedDict()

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
