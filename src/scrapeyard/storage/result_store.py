"""Local filesystem + SQLite implementation of the ResultStore protocol."""

from __future__ import annotations

import asyncio
import errno
import heapq
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.common.dt import fmt_dt, parse_dt
from scrapeyard.common.ids import generate_run_id
from scrapeyard.common.paths import safe_join
from scrapeyard.common.qualification import qualification_checkpoint
from scrapeyard.common.time import utc_now
from scrapeyard.storage.database import db_transaction, get_db
from scrapeyard.storage.filesystem import (
    DirectoryEntryLimitExceeded,
    FileSizeLimitExceeded,
    FilesystemDeadlineReached,
    FilesystemWriteCancelled,
    JsonFileSizeLimitExceeded,
    cleanup_safe_to_thread,
    ensure_directory,
    read_bytes_file_no_follow,
    read_json_file_no_follow,
    remove_directories,
    write_bytes_file,
    write_json_file_bounded,
)
from scrapeyard.storage.types import (
    RECONCILIATION_COUNT_FIELDS,
    CleanupBacklogSnapshot,
    ReconciliationOperationFailure,
    ResultArtifactFailure,
    ResultArtifactFailureKind,
    ResultArtifactReadError,
    ResultMetadata,
    ResultPayload,
    ResultReconciliationReport,
    SaveResultMeta,
)

logger = logging.getLogger(__name__)
_RESULT_RUN_DIR_DEPTH = 3
_DELETE_ID_BATCH_SIZE = 500
_DEFAULT_CLEANUP_BATCH_SIZE = 500
_DEFAULT_MAX_SERIALIZED_RESULT_BYTES = 50 * 1024 * 1024
_DEFAULT_MAX_ARTIFACT_TREE_BYTES = 150 * 1024 * 1024
_DEFAULT_MAX_ARTIFACT_TREE_ENTRIES = 10_000
_ATOMIC_TEMP_PATTERN = re.compile(
    r"^\.(?:results\.json|dynamic-main\.png|stealthy-main\.png)\."
    r"[1-9][0-9]*\.[0-9a-f]{32}\.tmp$"
)
_ARTIFACT_FAILURE_COUNT_FIELD = {
    ResultArtifactFailureKind.missing: "missing_result_files",
    ResultArtifactFailureKind.corrupt: "corrupt_result_files",
    ResultArtifactFailureKind.unreadable: "unreadable_result_files",
    ResultArtifactFailureKind.unsafe: "unsafe_metadata_paths",
}

_EXPIRED_RESULTS_QUERY = (
    "SELECT id, file_path FROM results_meta WHERE created_at < ? "
    "ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?"
)
_JOB_RESULTS_DELETE_QUERY = "SELECT id, file_path FROM results_meta WHERE job_id=?"
_EXCESS_RESULTS_PER_JOB_QUERY = """
SELECT id, file_path FROM (
    SELECT r.id, r.file_path, r.created_at,
           ROW_NUMBER() OVER (
               PARTITION BY r.job_id
               ORDER BY r.created_at DESC, r.id DESC
           ) AS rn
    FROM (
        SELECT job_id FROM results_meta
        GROUP BY job_id
        HAVING COUNT(*) > ?
    ) AS over_cap
    CROSS JOIN results_meta AS r ON r.job_id = over_cap.job_id
) WHERE rn > ?
ORDER BY created_at ASC, id ASC
LIMIT ? OFFSET ?
"""


def _build_result_lookup_query(
    job_id: str,
    run_id: str | None,
) -> tuple[str, tuple[object, ...]]:
    if run_id is not None:
        return (
            "SELECT job_id, project, run_id, status, record_count, file_path, created_at"
            " FROM results_meta"
            " WHERE job_id=? AND run_id=?",
            (job_id, run_id),
        )
    return (
        "SELECT job_id, project, run_id, status, record_count, file_path, created_at"
        " FROM results_meta"
        " WHERE job_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
        (job_id,),
    )


# Directory, then results.json device, inode, size, mtime_ns and ctime_ns.
_ArtifactFingerprint = tuple[str, int, int, int, int, int]


def _cleanup_unsaved_artifact(path: Path, run_dir: Path, remove_dir: bool) -> None:
    with suppress(FileNotFoundError):
        path.unlink()
    if remove_dir:
        with suppress(OSError):
            run_dir.rmdir()


def _unlink_if_exists(path: Path) -> None:
    with suppress(FileNotFoundError):
        path.unlink()


def _prepare_save_target(run_dir: Path, path: Path) -> tuple[bool, Path | None, bytes | None]:
    run_dir_existed = run_dir.exists()
    ensure_directory(run_dir)
    if not run_dir_existed:
        return False, None, None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True, None, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return True, None, read_bytes_file_no_follow(path)
    backup_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        os.link(path, backup_path, follow_symlinks=False)
    except OSError:
        _unlink_if_exists(backup_path)
        return True, None, read_bytes_file_no_follow(path)
    return True, backup_path, None


def _restore_hardlinked_backup(backup_path: Path, path: Path) -> None:
    os.replace(backup_path, path)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(path.parent, dir_flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _remove_dir_returning_existed(run_dir: Path) -> bool:
    existed = run_dir.is_dir() and not run_dir.is_symlink()
    remove_directories([run_dir])
    return existed


@dataclass(frozen=True, slots=True)
class _RunIdentity:
    project: str
    job_name: str
    run_id: str

    @property
    def identifier(self) -> str:
        return "/".join(part[:80] for part in (self.project, self.job_name, self.run_id))


@dataclass(frozen=True, slots=True)
class _RemovalCandidate:
    identity: _RunIdentity
    path: Path
    size: int
    recent: bool = False


@dataclass(frozen=True, slots=True)
class _ScannedArtifactEntry:
    cursor: tuple[str, str, str]
    run_candidate: _RemovalCandidate | None = None
    temp_candidates: tuple[_RemovalCandidate, ...] = ()
    recent_temp_count: int = 0
    entries_inspected: int = 1
    run_dirs_inspected: int = 0
    malformed_entries: int = 0
    scan_failure: ReconciliationOperationFailure | None = None


@dataclass(slots=True)
class _SaveLockEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@dataclass(slots=True)
class _ReconciliationState:
    counts: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(RECONCILIATION_COUNT_FIELDS, 0)
    )
    artifact_failures: list[ResultArtifactFailure] = field(default_factory=list)
    operation_failures: list[ReconciliationOperationFailure] = field(default_factory=list)

    def inc(self, field_name: str, delta: int = 1) -> None:
        self.counts[field_name] += delta

    def report(
        self,
        *,
        dry_run: bool,
        metadata_scan_exhausted: bool,
        filesystem_scan_exhausted: bool,
    ) -> ResultReconciliationReport:
        return ResultReconciliationReport(
            dry_run=dry_run,
            metadata_scan_exhausted=metadata_scan_exhausted,
            filesystem_scan_exhausted=filesystem_scan_exhausted,
            artifact_failures=tuple(self.artifact_failures),
            operation_failures=tuple(self.operation_failures),
            **self.counts,
        )


class LocalResultStore:
    """Stores scrape results on the local filesystem with metadata in SQLite.

    Parameters
    ----------
    results_dir:
        Root directory for result files.
    job_lookup:
        Async callable that takes a ``job_id`` and returns ``(project, job_name)``.
    """

    def __init__(
        self,
        results_dir: str,
        job_lookup: Callable[[str], Awaitable[tuple[str, str]]],
        active_run_lookup: Callable[[str, str, str], Awaitable[bool]] | None = None,
        *,
        active_runs_snapshot: Callable[[], Awaitable[set[tuple[str, str, str]]]] | None = None,
        max_serialized_result_bytes: int = _DEFAULT_MAX_SERIALIZED_RESULT_BYTES,
        max_artifact_tree_bytes: int = _DEFAULT_MAX_ARTIFACT_TREE_BYTES,
        max_artifact_tree_entries: int = _DEFAULT_MAX_ARTIFACT_TREE_ENTRIES,
    ) -> None:
        if max_serialized_result_bytes < 1:
            raise ValueError("max_serialized_result_bytes must be positive")
        if max_artifact_tree_bytes < 1:
            raise ValueError("max_artifact_tree_bytes must be positive")
        if max_artifact_tree_entries < 1:
            raise ValueError("max_artifact_tree_entries must be positive")
        self._results_dir = Path(results_dir)
        self._resolved_root = Path(os.path.abspath(self._results_dir))
        self._job_lookup = job_lookup
        self._active_run_lookup = active_run_lookup
        self._active_runs_snapshot = active_runs_snapshot
        self._max_serialized_result_bytes = max_serialized_result_bytes
        self._max_artifact_tree_bytes = max_artifact_tree_bytes
        self._max_artifact_tree_entries = max_artifact_tree_entries
        self._save_locks: dict[Path, _SaveLockEntry] = {}
        self._reconciliation_lock = asyncio.Lock()
        # Artifacts that parsed cleanly, by results_meta ID (never reused).
        self._validated_artifacts: dict[int, _ArtifactFingerprint] = {}

    @asynccontextmanager
    async def _save_guard(self, run_dir: Path) -> AsyncIterator[None]:
        """Serialize replacement of one artifact without blocking other runs."""

        entry = self._save_locks.get(run_dir)
        if entry is None:
            entry = _SaveLockEntry()
            self._save_locks[run_dir] = entry
        entry.users += 1
        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            entry.users -= 1
            if entry.users == 0 and self._save_locks.get(run_dir) is entry:
                self._save_locks.pop(run_dir, None)

    def _root(self) -> Path:
        # Paths are stored under the directory as configured. Resolving only
        # the root put every one of them outside it when the configured
        # directory was reached through a symlink, so no result could be
        # saved while readiness passed. Links below the root are refused.
        return self._resolved_root

    def _checked_result_dir_stat(self, file_path: str) -> tuple[Path, os.stat_result | None]:
        path = Path(file_path)
        if ".." in path.parts:
            raise ValueError(f"Unsafe result path outside results_dir: {file_path!r}")
        root = self._root()
        resolved = Path(os.path.abspath(path))
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Unsafe result path outside results_dir: {file_path!r}") from exc
        if len(relative.parts) != _RESULT_RUN_DIR_DEPTH:
            raise ValueError(
                f"Unsafe result path must identify a project/job/run directory: {file_path!r}"
            )
        current = root
        last_stat: os.stat_result | None = None
        for part in relative.parts:
            current = current / part
            try:
                last_stat = current.lstat()
            except FileNotFoundError:
                last_stat = None
                continue
            if stat.S_ISLNK(last_stat.st_mode):
                raise ValueError(
                    f"Unsafe symlinked result path may resolve outside results_dir: {file_path!r}"
                )
        return resolved, last_stat

    def _checked_result_dir(self, file_path: str) -> Path:
        return self._checked_result_dir_stat(file_path)[0]

    @staticmethod
    async def _load_reconciliation_cursors(
    ) -> tuple[int, tuple[str, str, str] | None]:
        async with get_db("results_meta.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT metadata_cursor, filesystem_project,
                          filesystem_job_name, filesystem_run_id
                   FROM result_reconciliation_state
                   WHERE singleton = 1"""
            )
            row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Result reconciliation cursor state is missing")
        filesystem_cursor = None
        if row["filesystem_project"] is not None:
            filesystem_cursor = (
                str(row["filesystem_project"]),
                str(row["filesystem_job_name"]),
                str(row["filesystem_run_id"]),
            )
        return int(row["metadata_cursor"]), filesystem_cursor

    @staticmethod
    async def _save_reconciliation_cursors(
        metadata_cursor: int,
        filesystem_cursor: tuple[str, str, str] | None,
    ) -> None:
        filesystem_parts: tuple[str | None, str | None, str | None] = (
            (None, None, None) if filesystem_cursor is None else filesystem_cursor
        )
        async with get_db("results_meta.db") as db, db_transaction(db, immediate=True):
            cursor = await db.execute(
                """UPDATE result_reconciliation_state
                   SET metadata_cursor = ?, filesystem_project = ?,
                       filesystem_job_name = ?, filesystem_run_id = ?
                   WHERE singleton = 1""",
                (metadata_cursor, *filesystem_parts),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Result reconciliation cursor state is missing")

    async def _delete_metadata_ids(
        self,
        db: Any,
        rows: Sequence[Mapping[str, Any]],
    ) -> None:
        ids = [row["id"] for row in rows]
        for start in range(0, len(ids), _DELETE_ID_BATCH_SIZE):
            batch = ids[start : start + _DELETE_ID_BATCH_SIZE]
            placeholders = ",".join("?" for _ in batch)
            await db.execute(
                f"DELETE FROM results_meta WHERE id IN ({placeholders})",
                batch,
            )
        for row_id in ids:
            self._validated_artifacts.pop(int(row_id), None)

    def _resolve_retention_identities(
        self,
        rows: Sequence[Mapping[str, Any]],
    ) -> list[tuple[Mapping[str, Any], _RunIdentity | None, Path | None]]:
        resolved: list[tuple[Mapping[str, Any], _RunIdentity | None, Path | None]] = []
        root = self._root()
        for row in rows:
            file_path = str(row["file_path"])
            try:
                path = self._checked_result_dir(file_path)
                relative = path.relative_to(root)
                identity = _RunIdentity(*relative.parts)
            except (OSError, TypeError, ValueError):
                logger.warning("Skipping unsafe result directory during cleanup: %r", file_path)
                resolved.append((row, None, None))
            else:
                resolved.append((row, identity, path))
        return resolved

    def _checked_lifecycle_dirs(
        self,
        rows: Sequence[Mapping[str, Any]],
        additional_paths: Sequence[Path],
    ) -> list[Path]:
        paths = [self._checked_result_dir(str(row["file_path"])) for row in rows]
        paths.extend(self._checked_result_dir(str(path)) for path in additional_paths)
        return list(dict.fromkeys(paths))

    def _matches_candidate_path(
        self,
        rows: Sequence[Mapping[str, Any]],
        candidate_path: Path,
    ) -> bool:
        for row in rows:
            try:
                if self._checked_result_dir(str(row["file_path"])) == candidate_path:
                    return True
            except (OSError, ValueError):
                continue
        return False

    def _resolve_referenced_paths(
        self,
        rows: Sequence[Mapping[str, Any]],
        candidate_paths: set[Path],
    ) -> set[Path]:
        referenced: set[Path] = set()
        for row in rows:
            try:
                checked = self._checked_result_dir(str(row["file_path"]))
            except (OSError, ValueError):
                continue
            if checked in candidate_paths:
                referenced.add(checked)
        return referenced

    async def _batch_referenced_paths(
        self,
        candidates: Sequence[_RemovalCandidate],
    ) -> set[Path]:
        if not candidates:
            return set()
        by_project: dict[str, set[str]] = {}
        candidate_paths: set[Path] = set()
        for candidate in candidates:
            by_project.setdefault(candidate.identity.project, set()).add(
                candidate.identity.run_id
            )
            candidate_paths.add(candidate.path)
        meta_rows: list[Mapping[str, Any]] = []
        async with get_db("results_meta.db", readonly=True) as db:
            for project, run_ids in by_project.items():
                sorted_ids = sorted(run_ids)
                for start in range(0, len(sorted_ids), _DELETE_ID_BATCH_SIZE):
                    chunk = sorted_ids[start : start + _DELETE_ID_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    cursor = await db.execute(
                        f"SELECT file_path FROM results_meta "
                        f"WHERE project = ? AND run_id IN ({placeholders})",
                        (project, *chunk),
                    )
                    meta_rows.extend(cast(list[Mapping[str, Any]], await cursor.fetchall()))
        if not meta_rows:
            return set()
        return await cleanup_safe_to_thread(
            self._resolve_referenced_paths,
            meta_rows,
            candidate_paths,
        )

    async def _delete_retention_batch(
        self,
        query: str,
        base_params: Sequence[object],
        *,
        limit: int,
    ) -> int:
        inactive_rows: list[Mapping[str, Any]] = []
        removal_paths: list[Path] = []
        seen_ids: set[int] = set()
        offset = 0
        inspected = 0
        max_inspected = limit * 2
        active_snapshot: set[tuple[str, str, str]] | None = None
        snapshot_loaded = False
        lookup_error: Exception | None = None

        while len(inactive_rows) < limit and inspected < max_inspected:
            fetch_limit = min(limit - len(inactive_rows), max_inspected - inspected)
            async with get_db("results_meta.db", readonly=True) as db:
                cursor = await db.execute(query, (*base_params, fetch_limit, offset))
                rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
            if not rows:
                break
            offset += len(rows)
            inspected += len(rows)
            unseen_rows = [row for row in rows if int(row["id"]) not in seen_ids]
            seen_ids.update(int(row["id"]) for row in unseen_rows)
            if not unseen_rows:
                if len(rows) < fetch_limit:
                    break
                continue
            resolved_rows = await cleanup_safe_to_thread(
                self._resolve_retention_identities, unseen_rows
            )
            skipped_active = False
            for row, identity, checked_path in resolved_rows:
                if identity is None:
                    # Unsafe metadata is still eligible for metadata cleanup; its
                    # unsafe filesystem path is skipped below.
                    inactive_rows.append(row)
                    continue
                try:
                    if self._active_runs_snapshot is not None:
                        if not snapshot_loaded:
                            active_snapshot = await self._active_runs_snapshot()
                            snapshot_loaded = True
                        assert active_snapshot is not None
                        active = (
                            identity.project,
                            identity.job_name,
                            identity.run_id,
                        ) in active_snapshot
                    else:
                        active = await self._active(identity)
                except Exception as exc:
                    logger.error(
                        "Result retention active-run lookup failed run=%s "
                        "error_type=%s recovery_action=retry_next_cleanup_pass",
                        identity.identifier,
                        type(exc).__name__,
                    )
                    lookup_error = exc
                    break
                if active:
                    skipped_active = True
                    logger.info(
                        "Result retention skipped active run=%s "
                        "recovery_action=retry_after_run_finalization",
                        identity.identifier,
                    )
                    continue
                inactive_rows.append(row)
                if checked_path is not None:
                    removal_paths.append(checked_path)
            if lookup_error is not None or len(rows) < fetch_limit or not skipped_active:
                break

        if inactive_rows:
            async with get_db("results_meta.db") as db, db_transaction(db, immediate=True):
                await self._delete_metadata_ids(db, inactive_rows)
            # Delete files after metadata so a crash leaves orphaned files
            # (recoverable) rather than orphaned metadata rows pointing to
            # missing files. The database context has exited here so filesystem
            # latency cannot block unrelated metadata access.
            await cleanup_safe_to_thread(self._remove_run_dirs, removal_paths)
        if lookup_error is not None:
            raise lookup_error
        return len(inactive_rows)

    async def _delete_files_then_ids(
        self,
        rows: Sequence[Mapping[str, Any]],
        additional_paths: Sequence[Path] = (),
    ) -> int:
        """Delete explicit lifecycle artifacts before their resumable metadata.

        Unlike general retention cleanup, cancellation/deletion must be safely
        retryable after a filesystem fault. Keeping metadata until every
        contained directory removal succeeds preserves the paths for a retry.
        The metadata database is not held while directories are removed, so a
        large removal cannot stall result saves and reads. Rows are deleted by
        ID, which AUTOINCREMENT never reuses, so a row replaced meanwhile
        survives.
        """

        if not rows and not additional_paths:
            return 0
        paths = await cleanup_safe_to_thread(
            self._checked_lifecycle_dirs,
            rows,
            additional_paths,
        )
        await cleanup_safe_to_thread(self._remove_run_dirs, paths)
        if rows:
            async with get_db("results_meta.db") as db, db_transaction(db):
                await self._delete_metadata_ids(db, rows)
        return len(rows)

    async def save_result(
        self,
        job_id: str,
        data: Any,
        *,
        run_id: str | None = None,
        status: str = "complete",
        record_count: int | None = None,
        budget: RunBudget | None = None,
        max_serialized_bytes: int | None = None,
    ) -> SaveResultMeta:
        project, job_name = await self._job_lookup(job_id)
        run_id = run_id or generate_run_id()
        effective_limit = (
            budget.max_serialized_result_bytes
            if budget is not None
            else (
                max_serialized_bytes
                if max_serialized_bytes is not None
                else self._max_serialized_result_bytes
            )
        )

        run_dir = await cleanup_safe_to_thread(
            self._checked_result_dir,
            str(safe_join(self._results_dir, project, job_name, run_id)),
        )
        async with self._save_guard(run_dir):
            path = run_dir / "results.json"
            run_dir_existed, backup_path, previous_payload = await cleanup_safe_to_thread(
                _prepare_save_target,
                run_dir,
                path,
            )

            artifact_replaced = False
            metadata_committed = False
            serialized_bytes = 0
            write_cancelled = threading.Event()

            def write_checkpoint() -> None:
                if write_cancelled.is_set():
                    raise FilesystemWriteCancelled
                if budget is not None:
                    budget.check_deadline()

            def mark_metadata_committed() -> None:
                nonlocal metadata_committed
                metadata_committed = True

            async def restore_previous() -> None:
                """Put back the prior artifact, or remove this run's new one."""
                if backup_path is not None:
                    if artifact_replaced:
                        await cleanup_safe_to_thread(_restore_hardlinked_backup, backup_path, path)
                elif previous_payload is not None:
                    if artifact_replaced:
                        await cleanup_safe_to_thread(write_bytes_file, path, previous_payload)
                else:
                    await cleanup_safe_to_thread(
                        _cleanup_unsaved_artifact,
                        path,
                        run_dir,
                        not run_dir_existed,
                    )

            try:
                try:
                    serialized_bytes = await cleanup_safe_to_thread(
                        write_json_file_bounded,
                        path,
                        data,
                        effective_limit,
                        write_checkpoint,
                        cancel_on_cancellation=write_cancelled.set,
                    )
                    artifact_replaced = True
                except (
                    JsonFileSizeLimitExceeded,
                    BudgetExceeded,
                    FilesystemWriteCancelled,
                    TypeError,
                    ValueError,
                ):
                    raise
                except BaseException:
                    artifact_replaced = True
                    raise
                qualification_checkpoint("after_result_artifact_write")
                if budget is not None:
                    budget.check_deadline()

                async with (
                    get_db("results_meta.db") as db,
                    db_transaction(db, on_commit=mark_metadata_committed),
                ):
                    # Single atomic statement — the UNIQUE index on (job_id, run_id)
                    # lets INSERT OR REPLACE handle the upsert without a separate DELETE.
                    await db.execute(
                        """INSERT OR REPLACE INTO results_meta
                               (job_id, project, run_id, status, record_count,
                                file_path, created_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            job_id,
                            project,
                            run_id,
                            status,
                            record_count,
                            str(run_dir),
                            utc_now().isoformat(),
                        ),
                    )
                if budget is not None:
                    budget.check_deadline()
            except JsonFileSizeLimitExceeded as exc:
                await restore_previous()
                if budget is not None:
                    budget.enforce_serialized_result_bytes(exc.observed_bytes)
                raise BudgetExceeded(
                    BudgetLimitName.serialized_result_bytes,
                    effective_limit,
                    exc.observed_bytes,
                ) from None
            except BaseException:
                if not metadata_committed:
                    await restore_previous()
                raise
            finally:
                if backup_path is not None:
                    await cleanup_safe_to_thread(_unlink_if_exists, backup_path)

        return SaveResultMeta(
            run_id=run_id,
            file_path=str(run_dir),
            record_count=record_count,
            serialized_bytes=serialized_bytes,
        )

    async def _read_result_payload(
        self,
        *,
        job_id: str,
        project: str,
        run_id: str,
        status: str,
        file_path: str,
    ) -> ResultPayload:
        run_dir = await cleanup_safe_to_thread(self._checked_result_dir, file_path)
        path = run_dir / "results.json"
        try:
            data = await asyncio.to_thread(
                read_json_file_no_follow,
                path,
                max_bytes=self._max_serialized_result_bytes,
            )
        except (FileSizeLimitExceeded, json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning(
                "Result artifact unavailable job_id=%s run_id=%s classification=corrupt "
                "error_type=%s",
                job_id,
                run_id,
                type(exc).__name__,
            )
            raise ResultArtifactReadError("Result artifact is unavailable") from exc
        if isinstance(data, dict):
            expected = {"job_id": job_id, "run_id": run_id, "project": project}
            for field_name, expected_value in expected.items():
                if field_name in data and data[field_name] != expected_value:
                    raise ResultArtifactReadError(
                        f"Result artifact identity mismatch: {field_name}"
                    )
        return ResultPayload(run_id=run_id, data=data, status=status)

    async def get_result(
        self,
        job_id: str,
        run_id: str | None = None,
    ) -> ResultPayload:
        sql, params = _build_result_lookup_query(job_id, run_id)

        async with get_db("results_meta.db", readonly=True) as db:
            cursor = await db.execute(sql, params)
            row = await cursor.fetchone()

        if row is None:
            raise KeyError(
                f"No results found for job {job_id!r}" + (f" run {run_id!r}" if run_id else "")
            )

        return await self._read_result_payload(
            job_id=str(row["job_id"]),
            project=str(row["project"]),
            run_id=str(row["run_id"]),
            status=str(row["status"]),
            file_path=str(row["file_path"]),
        )

    async def get_result_for_metadata(self, meta: ResultMetadata) -> ResultPayload:
        """Load the result artifact for *meta* without re-querying results_meta.db."""

        return await self._read_result_payload(
            job_id=meta.job_id,
            project=meta.project,
            run_id=meta.run_id,
            status=meta.status,
            file_path=meta.file_path,
        )

    async def get_result_metadata(
        self,
        job_id: str,
        run_id: str | None = None,
    ) -> ResultMetadata | None:
        """Return explicit or deterministically newest metadata without its artifact."""

        sql, params = _build_result_lookup_query(job_id, run_id)
        async with get_db("results_meta.db", readonly=True) as db:
            cursor = await db.execute(sql, params)
            row = await cursor.fetchone()
        if row is None:
            return None
        created_at = parse_dt(cast(str | None, row["created_at"]))
        if created_at is None:
            raise ValueError(
                "Stored result metadata is missing created_at "
                f"for job_id={job_id!r} run_id={run_id!r}"
            )
        return ResultMetadata(
            job_id=str(row["job_id"]),
            project=str(row["project"]),
            run_id=str(row["run_id"]),
            status=str(row["status"]),
            record_count=cast(int | None, row["record_count"]),
            file_path=str(row["file_path"]),
            created_at=created_at,
        )

    async def delete_results(
        self,
        job_id: str,
        *,
        owned_run_ids: tuple[str, ...] = (),
    ) -> None:
        """Delete all exact job/run artifacts with filesystem-first ordering."""

        project, job_name = await self._job_lookup(job_id)
        expected_paths = [
            safe_join(self._results_dir, project, job_name, run_id)
            for run_id in owned_run_ids
        ]
        async with get_db("results_meta.db", readonly=True) as db:
            cursor = await db.execute(_JOB_RESULTS_DELETE_QUERY, (job_id,))
            rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
        await self._delete_files_then_ids(rows, expected_paths)

    async def delete_result(self, job_id: str, run_id: str) -> bool:
        """Delete one run artifact, including an unindexed browser-debug directory."""
        async with get_db("results_meta.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT id, file_path
                   FROM results_meta
                   WHERE job_id = ? AND run_id = ?""",
                (job_id, run_id),
            )
            rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
        if await self._delete_files_then_ids(rows):
            return True

        project, job_name = await self._job_lookup(job_id)
        run_dir = await cleanup_safe_to_thread(
            self._checked_result_dir,
            str(safe_join(self._results_dir, project, job_name, run_id)),
        )
        return await cleanup_safe_to_thread(_remove_dir_returning_existed, run_dir)

    @staticmethod
    def _record_artifact_failure(
        state: _ReconciliationState,
        row: Mapping[str, Any],
        kind: ResultArtifactFailureKind,
        error_type: str | None = None,
    ) -> None:
        state.inc(_ARTIFACT_FAILURE_COUNT_FIELD[kind])
        state.artifact_failures.append(
            ResultArtifactFailure(
                job_id=str(row["job_id"])[:128],
                run_id=str(row["run_id"])[:128],
                kind=kind,
                error_type=error_type,
            )
        )

    def _validate_metadata_row(
        self,
        row: Mapping[str, Any],
        state: _ReconciliationState,
        deadline_reached: Callable[[], bool],
    ) -> None:
        row_id = int(row["id"])
        validated = self._validated_artifacts.pop(row_id, None)
        try:
            run_dir, run_stat = self._checked_result_dir_stat(str(row["file_path"]))
        except (OSError, ValueError) as exc:
            self._record_artifact_failure(
                state, row, ResultArtifactFailureKind.unsafe, type(exc).__name__
            )
            return
        result_path = run_dir / "results.json"
        try:
            if run_stat is None:
                raise FileNotFoundError(run_dir)
            result_stat = result_path.lstat()
            if not stat.S_ISDIR(run_stat.st_mode) or not stat.S_ISREG(result_stat.st_mode):
                self._record_artifact_failure(state, row, ResultArtifactFailureKind.unsafe)
                return
            # Results are only ever replaced atomically, so a file with the same
            # inode, size and timestamps as when it last parsed is still valid.
            # Each store instance parses every retained artifact once.
            fingerprint = (
                str(run_dir),
                result_stat.st_dev,
                result_stat.st_ino,
                result_stat.st_size,
                result_stat.st_mtime_ns,
                result_stat.st_ctime_ns,
            )
            if validated != fingerprint:
                read_json_file_no_follow(
                    result_path,
                    max_bytes=self._max_serialized_result_bytes,
                    deadline_reached=deadline_reached,
                )
        except FilesystemDeadlineReached:
            raise
        except FileNotFoundError as exc:
            self._record_artifact_failure(
                state, row, ResultArtifactFailureKind.missing, type(exc).__name__
            )
            return
        except (FileSizeLimitExceeded, json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._record_artifact_failure(
                state, row, ResultArtifactFailureKind.corrupt, type(exc).__name__
            )
            return
        except OSError as exc:
            self._record_artifact_failure(
                state, row, ResultArtifactFailureKind.unreadable, type(exc).__name__
            )
            return
        self._validated_artifacts[row_id] = fingerprint
        state.inc("valid_artifacts")

    def _forget_unlisted_artifacts(
        self,
        after_id: int,
        rows: Sequence[Mapping[str, Any]],
        *,
        exhausted: bool,
    ) -> None:
        """Drop remembered validations for rows a completed page no longer lists.

        A row replaced by ``save_result`` or deleted while its validation was
        in flight can leave an entry behind. IDs only grow, so an ID that a
        page covered without returning no longer exists, and neither does one
        above the last row of an exhausted pass. Call this on the event loop
        after the validation thread has finished.
        """

        listed = {int(row["id"]) for row in rows}
        upper = int(rows[-1]["id"]) if rows else after_id
        stale = [
            row_id
            for row_id in self._validated_artifacts
            if row_id > after_id and (exhausted or row_id <= upper) and row_id not in listed
        ]
        for row_id in stale:
            del self._validated_artifacts[row_id]

    def _validate_metadata_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        state: _ReconciliationState,
        deadline_reached: Callable[[], bool],
    ) -> int:
        """Validate rows until the deadline and return the completed prefix size."""

        completed = 0
        for row in rows:
            if deadline_reached():
                break
            try:
                self._validate_metadata_row(row, state, deadline_reached)
            except FilesystemDeadlineReached:
                break
            state.inc("metadata_rows_inspected")
            completed += 1
        return completed

    def _directory_entries(
        self,
        directory: Path,
        *,
        limit: int | None = None,
    ) -> list[tuple[str, Path, os.stat_result]]:
        """List one directory through a non-following, entry-bounded descriptor."""

        entry_limit = self._max_artifact_tree_entries if limit is None else limit
        if entry_limit < 0:
            raise ValueError("directory entry limit must not be negative")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(directory, flags)
        try:
            with os.scandir(descriptor) as entries:
                result: list[tuple[str, Path, os.stat_result]] = []
                for entry in entries:
                    if len(result) >= entry_limit:
                        raise DirectoryEntryLimitExceeded(
                            f"Directory exceeds the {entry_limit}-entry scan ceiling"
                        )
                    result.append(
                        (
                            entry.name,
                            directory / entry.name,
                            entry.stat(follow_symlinks=False),
                        )
                    )
        finally:
            os.close(descriptor)
        result.sort(key=lambda item: item[0])
        return result

    def _tree_snapshot(
        self,
        run_dir: Path,
        deadline_reached: Callable[[], bool] | None = None,
    ) -> tuple[int, float, list[tuple[Path, int, float]]]:
        """Return a deadline-, byte-, and entry-bounded non-following snapshot."""

        if deadline_reached is not None and deadline_reached():
            raise FilesystemDeadlineReached
        root_stat = run_dir.lstat()
        if not stat.S_ISDIR(root_stat.st_mode) or stat.S_ISLNK(root_stat.st_mode):
            raise ValueError("run candidate is not a regular directory")
        total_bytes = 0
        total_entries = 0
        newest_mtime = root_stat.st_mtime
        temporary_files: list[tuple[Path, int, float]] = []
        pending = [run_dir]
        while pending:
            if deadline_reached is not None and deadline_reached():
                raise FilesystemDeadlineReached
            directory = pending.pop()
            remaining_entries = self._max_artifact_tree_entries - total_entries
            entries = self._directory_entries(directory, limit=remaining_entries)
            for entry_name, entry_path, entry_stat in entries:
                if deadline_reached is not None and deadline_reached():
                    raise FilesystemDeadlineReached
                total_entries += 1
                newest_mtime = max(newest_mtime, entry_stat.st_mtime)
                mode = entry_stat.st_mode
                if stat.S_ISLNK(mode):
                    continue
                if stat.S_ISDIR(mode):
                    pending.append(entry_path)
                elif stat.S_ISREG(mode):
                    total_bytes += entry_stat.st_size
                    if total_bytes > self._max_artifact_tree_bytes:
                        raise FileSizeLimitExceeded(
                            "Artifact tree exceeds the configured byte scan ceiling"
                        )
                    if _ATOMIC_TEMP_PATTERN.fullmatch(entry_name):
                        temporary_files.append(
                            (entry_path, entry_stat.st_size, entry_stat.st_mtime)
                        )
        temporary_files.sort(key=lambda item: str(item[0]))
        return total_bytes, newest_mtime, temporary_files

    def _scan_artifacts(
        self,
        state: _ReconciliationState,
        cutoff_timestamp: float,
        limit: int,
        after: tuple[str, str, str] | None,
        deadline_reached: Callable[[], bool],
    ) -> tuple[list[_ScannedArtifactEntry], bool]:
        """Scan at most *limit* runs or empty/malformed namespace entries."""

        scanned_entries: list[_ScannedArtifactEntry] = []
        root = self._root()

        def namespace_leaves(
            parts: tuple[str, ...],
        ) -> Iterator[tuple[tuple[str, ...], bool, ReconciliationOperationFailure | None]]:
            directory = root.joinpath(*parts)
            try:
                if deadline_reached():
                    raise FilesystemDeadlineReached
                # The root may be reached through a link; nothing below it.
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                if parts:
                    flags |= getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(directory, flags)
                try:
                    with os.scandir(descriptor) as entries:
                        def remaining_entries() -> Iterator[tuple[str, bool]]:
                            for entry in entries:
                                if deadline_reached():
                                    raise FilesystemDeadlineReached
                                if after is None or (*parts, entry.name) >= after[:len(parts) + 1]:
                                    yield entry.name, entry.is_dir(follow_symlinks=False)

                        # One lookahead plus the parent containing the previous cursor.
                        # ponytail: paging rescans names; index namespaces if enumeration
                        # becomes the dominant part of the cleanup deadline.
                        children = heapq.nsmallest(
                            limit + 2, remaining_entries(), key=lambda item: item[0]
                        )
                finally:
                    os.close(descriptor)
            except FilesystemDeadlineReached:
                raise
            except FileNotFoundError:
                if parts:
                    yield parts, False, None
                return
            except OSError as exc:
                if parts and (
                    isinstance(exc, NotADirectoryError)
                    or exc.errno in {errno.ELOOP, errno.ENOTDIR}
                ):
                    yield parts, True, None
                    return
                failure = ReconciliationOperationFailure(
                    ("scan_root", "scan_project", "scan_job")[len(parts)],
                    "/".join(part[:80] for part in parts) or ".",
                    type(exc).__name__,
                )
                if parts:
                    yield parts, False, failure
                else:
                    state.operation_failures.append(failure)
                return
            if not children and parts:
                yield parts, False, None
            for name, is_dir in children:
                child = (*parts, name)
                if not is_dir:
                    yield child, True, None
                    continue
                if len(child) == _RESULT_RUN_DIR_DEPTH:
                    yield child, False, None
                    continue
                yield from namespace_leaves(child)

        try:
            for parts, is_malformed, parent_failure in namespace_leaves(()):
                # Empty strings represent parent entries in the existing durable cursor.
                cursor = cast(tuple[str, str, str], parts + ("",) * (3 - len(parts)))
                if after is not None and cursor <= after:
                    continue
                if deadline_reached() or len(scanned_entries) >= limit:
                    return scanned_entries, False
                if len(parts) < _RESULT_RUN_DIR_DEPTH:
                    scanned_entries.append(
                        _ScannedArtifactEntry(
                            cursor,
                            entries_inspected=1,
                            malformed_entries=1 if is_malformed else 0,
                            scan_failure=parent_failure,
                        )
                    )
                    continue
                identity = _RunIdentity(*cursor)
                try:
                    if is_malformed:
                        scanned_entries.append(
                            _ScannedArtifactEntry(
                                cursor,
                                entries_inspected=1,
                                malformed_entries=1,
                            )
                        )
                        continue
                    run_path = root.joinpath(*parts)
                    run_dir, run_stat = self._checked_result_dir_stat(str(run_path))
                    if run_stat is None or not stat.S_ISDIR(run_stat.st_mode):
                        scanned_entries.append(
                            _ScannedArtifactEntry(
                                cursor,
                                entries_inspected=1,
                                malformed_entries=1,
                            )
                        )
                        continue
                    total_bytes, newest_mtime, temporary_files = self._tree_snapshot(
                        run_dir,
                        deadline_reached,
                    )
                except FilesystemDeadlineReached:
                    return scanned_entries, False
                except (OSError, ValueError) as exc:
                    scanned_entries.append(
                        _ScannedArtifactEntry(
                            cursor,
                            entries_inspected=1,
                            scan_failure=ReconciliationOperationFailure(
                                "scan_run", identity.identifier, type(exc).__name__
                            ),
                        )
                    )
                    continue
                run_is_recent = newest_mtime >= cutoff_timestamp
                run_candidate = _RemovalCandidate(
                    identity,
                    run_dir,
                    total_bytes,
                    recent=run_is_recent,
                )
                temp_candidates: list[_RemovalCandidate] = []
                recent_temp_count = 0
                for temp_path, temp_size, temp_mtime in temporary_files:
                    if temp_mtime >= cutoff_timestamp or run_is_recent:
                        recent_temp_count += 1
                        continue
                    temp_candidates.append(_RemovalCandidate(identity, temp_path, temp_size))
                scanned_entries.append(
                    _ScannedArtifactEntry(
                        cursor,
                        run_candidate=run_candidate,
                        temp_candidates=tuple(temp_candidates),
                        recent_temp_count=recent_temp_count,
                        entries_inspected=1,
                        run_dirs_inspected=1,
                    )
                )
        except FilesystemDeadlineReached:
            return scanned_entries, False
        return scanned_entries, True

    def _remove_run_dirs(self, paths: Sequence[Path]) -> None:
        remove_directories(paths)
        for job_dir in {path.parent for path in paths}:
            self._prune_empty_namespace((job_dir.parent.name, job_dir.name))

    def _prune_empty_namespace(self, parts: tuple[str, ...]) -> None:
        """Best-effort rmdir of a job/project, without following symlinks."""

        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            # The root may be reached through a link; nothing below it.
            root_fd = os.open(self._root(), flags & ~getattr(os, "O_NOFOLLOW", 0))
            try:
                if len(parts) == 2:
                    project_fd = os.open(parts[0], flags, dir_fd=root_fd)
                    try:
                        os.rmdir(parts[1], dir_fd=project_fd)
                    finally:
                        os.close(project_fd)
                os.rmdir(parts[0], dir_fd=root_fd)
            finally:
                os.close(root_fd)
        except OSError:
            pass  # Nonempty, missing, and racing parents can wait for another scan.

    async def _active(self, identity: _RunIdentity) -> bool:
        if self._active_run_lookup is None:
            return False
        return await self._active_run_lookup(
            identity.project,
            identity.job_name,
            identity.run_id,
        )

    async def _metadata_references(self, candidate: _RemovalCandidate) -> bool:
        async with get_db("results_meta.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT file_path FROM results_meta
                   WHERE project = ? AND run_id = ?""",
                (candidate.identity.project, candidate.identity.run_id),
            )
            rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
        if not rows:
            return False
        return await cleanup_safe_to_thread(
            self._matches_candidate_path,
            rows,
            candidate.path,
        )

    def _remove_run_candidate(
        self,
        candidate: _RemovalCandidate,
        cutoff_timestamp: float,
        deadline_reached: Callable[[], bool] | None = None,
    ) -> tuple[str, int]:
        path = self._checked_result_dir(str(candidate.path))
        try:
            size, newest_mtime, _temporary_files = self._tree_snapshot(
                path,
                deadline_reached,
            )
        except FileNotFoundError:
            return "missing", 0
        if newest_mtime >= cutoff_timestamp:
            return "recent", 0
        if deadline_reached is not None and deadline_reached():
            raise FilesystemDeadlineReached
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError("recursive removal is not symlink-safe")
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            return "missing", 0
        self._prune_empty_namespace((candidate.identity.project, candidate.identity.job_name))
        return "removed", size

    def _remove_temp_candidates(
        self,
        run_dir_path: Path,
        candidates: Sequence[_RemovalCandidate],
        cutoff_timestamp: float,
        state: _ReconciliationState,
        deadline_reached: Callable[[], bool] | None = None,
    ) -> None:
        run_dir = self._checked_result_dir(str(run_dir_path))
        try:
            _size, newest_mtime, _temporary_files = self._tree_snapshot(
                run_dir,
                deadline_reached,
            )
        except FileNotFoundError:
            return
        if newest_mtime >= cutoff_timestamp:
            state.inc("recent_candidates_skipped", len(candidates))
            return
        for candidate in candidates:
            if deadline_reached is not None and deadline_reached():
                raise FilesystemDeadlineReached
            try:
                relative = candidate.path.relative_to(run_dir)
                if not relative.parts or ".." in relative.parts:
                    raise ValueError("unsafe temporary path")
                current = run_dir
                for part in relative.parts[:-1]:
                    current = current / part
                    mode = current.lstat().st_mode
                    if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
                        raise ValueError("symlinked temporary parent")
                temp_stat = candidate.path.lstat()
                if (
                    not _ATOMIC_TEMP_PATTERN.fullmatch(candidate.path.name)
                    or not stat.S_ISREG(temp_stat.st_mode)
                    or stat.S_ISLNK(temp_stat.st_mode)
                ):
                    raise ValueError("unsafe temporary candidate")
                if temp_stat.st_mtime >= cutoff_timestamp:
                    state.inc("recent_candidates_skipped")
                    continue
                if deadline_reached is not None and deadline_reached():
                    raise FilesystemDeadlineReached
                candidate.path.unlink()
                state.inc("files_removed")
                state.inc("removed_bytes", temp_stat.st_size)
            except FileNotFoundError:
                continue
            except FilesystemDeadlineReached:
                raise
            except Exception as exc:
                state.operation_failures.append(
                    ReconciliationOperationFailure(
                        "remove_temp",
                        candidate.identity.identifier,
                        type(exc).__name__,
                    )
                )

    async def _reconcile_scanned_entry(
        self,
        entry: _ScannedArtifactEntry,
        *,
        state: _ReconciliationState,
        cutoff_timestamp: float,
        dry_run: bool,
        blocking_stop_reached: Callable[[], bool],
        stop_blocking_work: Callable[[], None],
        referenced_paths: set[Path] | None = None,
        initial_active_check: Callable[[_RunIdentity], Awaitable[bool]] | None = None,
    ) -> bool:
        """Finish one scanned run entry, returning false on a cooperative stop."""

        candidate = entry.run_candidate
        if candidate is None:
            if not dry_run and not entry.cursor[2]:
                await cleanup_safe_to_thread(
                    self._prune_empty_namespace,
                    tuple(part for part in entry.cursor if part),
                )
            return True

        active_checker = initial_active_check or self._active

        async def active_or_failed(
            item: _RemovalCandidate,
            action: str,
            *,
            recheck: bool = False,
        ) -> bool:
            try:
                if recheck:
                    return await self._active(item.identity)
                return await active_checker(item.identity)
            except Exception as exc:
                state.operation_failures.append(
                    ReconciliationOperationFailure(
                        action, item.identity.identifier, type(exc).__name__
                    )
                )
                return True

        referenced = (
            candidate.path in referenced_paths
            if referenced_paths is not None
            else await self._metadata_references(candidate)
        )
        if referenced:
            if not entry.temp_candidates:
                state.inc("recent_candidates_skipped", entry.recent_temp_count)
                return True
            if blocking_stop_reached():
                return False
            temp_count = len(entry.temp_candidates)
            state.inc("stale_temporary_candidates", temp_count)
            if await active_or_failed(candidate, "check_active_temp"):
                state.inc("active_run_candidates_skipped", temp_count)
                state.inc("recent_candidates_skipped", entry.recent_temp_count)
                return True
            state.inc("files_would_remove", temp_count)
            if dry_run:
                state.inc("recent_candidates_skipped", entry.recent_temp_count)
                return True
            if await active_or_failed(candidate, "recheck_active_temp", recheck=True):
                state.inc("active_run_race_candidates_skipped", temp_count)
                state.inc("recent_candidates_skipped", entry.recent_temp_count)
                return True
            try:
                await cleanup_safe_to_thread(
                    self._remove_temp_candidates,
                    candidate.path,
                    entry.temp_candidates,
                    cutoff_timestamp,
                    state,
                    blocking_stop_reached,
                    cancel_on_cancellation=stop_blocking_work,
                )
            except FilesystemDeadlineReached:
                return False
            except Exception as exc:
                state.operation_failures.append(
                    ReconciliationOperationFailure(
                        "remove_temp",
                        candidate.identity.identifier,
                        type(exc).__name__,
                    )
                )
            state.inc("recent_candidates_skipped", entry.recent_temp_count)
            return True

        if candidate.recent:
            state.inc("recent_candidates_skipped")
            return True
        state.inc("orphan_candidates")
        if await active_or_failed(candidate, "check_active_run"):
            state.inc("active_run_candidates_skipped")
            return True
        state.inc("directories_would_remove")
        if dry_run:
            return True
        if await self._metadata_references(candidate):
            state.inc("metadata_race_candidates_skipped")
            return True
        if await active_or_failed(candidate, "recheck_active_run", recheck=True):
            state.inc("active_run_race_candidates_skipped")
            return True
        try:
            outcome, removed_bytes = await cleanup_safe_to_thread(
                self._remove_run_candidate,
                candidate,
                cutoff_timestamp,
                blocking_stop_reached,
                cancel_on_cancellation=stop_blocking_work,
            )
        except FilesystemDeadlineReached:
            return False
        except Exception as exc:
            state.operation_failures.append(
                ReconciliationOperationFailure(
                    "remove_run", candidate.identity.identifier, type(exc).__name__
                )
            )
            return True
        if outcome == "removed":
            state.inc("directories_removed")
            state.inc("removed_bytes", removed_bytes)
        elif outcome == "recent":
            state.inc("recent_candidates_skipped")
        return True

    async def reconcile_artifacts(
        self,
        *,
        grace_seconds: int,
        dry_run: bool,
        now: datetime | None = None,
        batch_size: int = _DEFAULT_CLEANUP_BATCH_SIZE,
        metadata_scan_limit: int | None = None,
        filesystem_scan_limit: int | None = None,
        deadline: float | None = None,
    ) -> ResultReconciliationReport:
        """Validate and reconcile one deadline-aware, cursor-paginated batch."""

        if grace_seconds < 1:
            raise ValueError("grace_seconds must be at least 1")
        if batch_size < 1:
            raise ValueError("result reconciliation batch_size must be positive")
        metadata_limit = batch_size if metadata_scan_limit is None else metadata_scan_limit
        filesystem_limit = (
            batch_size if filesystem_scan_limit is None else filesystem_scan_limit
        )
        if metadata_limit < 0 or filesystem_limit < 0:
            raise ValueError("result reconciliation scan limits must not be negative")
        observed_at = now or utc_now()
        cutoff_timestamp = (observed_at - timedelta(seconds=grace_seconds)).timestamp()
        async with self._reconciliation_lock:
            return await self._reconcile_artifact_page(
                cutoff_timestamp=cutoff_timestamp,
                dry_run=dry_run,
                metadata_limit=metadata_limit,
                filesystem_limit=filesystem_limit,
                deadline=deadline,
            )

    async def _reconcile_artifact_page(
        self,
        *,
        cutoff_timestamp: float,
        dry_run: bool,
        metadata_limit: int,
        filesystem_limit: int,
        deadline: float | None,
    ) -> ResultReconciliationReport:
        """Process and durably advance completed prefixes of both cursor pages."""

        state = _ReconciliationState()
        stop_requested = threading.Event()

        def deadline_reached() -> bool:
            return stop_requested.is_set() or (
                deadline is not None and time.monotonic() >= deadline
            )

        metadata_cursor, filesystem_cursor = await self._load_reconciliation_cursors()
        next_metadata_cursor = metadata_cursor
        metadata_exhausted = not metadata_limit
        if metadata_limit:
            metadata_exhausted = False
            if not deadline_reached():
                async with get_db("results_meta.db", readonly=True) as db:
                    cursor = await db.execute(
                        """SELECT id, job_id, run_id, file_path
                           FROM results_meta
                           WHERE id > ?
                           ORDER BY id
                           LIMIT ?""",
                        (metadata_cursor, metadata_limit + 1),
                    )
                    fetched_rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
                rows = fetched_rows[:metadata_limit]
                completed_rows = await cleanup_safe_to_thread(
                    self._validate_metadata_rows,
                    rows,
                    state,
                    deadline_reached,
                    cancel_on_cancellation=stop_requested.set,
                )
                metadata_exhausted = (
                    len(fetched_rows) <= metadata_limit and completed_rows == len(rows)
                )
                self._forget_unlisted_artifacts(
                    metadata_cursor,
                    rows[:completed_rows],
                    exhausted=metadata_exhausted,
                )
                if metadata_exhausted:
                    next_metadata_cursor = 0
                elif completed_rows:
                    next_metadata_cursor = int(rows[completed_rows - 1]["id"])

        next_filesystem_cursor = filesystem_cursor
        filesystem_exhausted = not filesystem_limit
        if filesystem_limit:
            filesystem_exhausted = False
            scanned_entries: list[_ScannedArtifactEntry] = []
            scan_exhausted = False
            if not deadline_reached():
                scanned_entries, scan_exhausted = await cleanup_safe_to_thread(
                    self._scan_artifacts,
                    state,
                    cutoff_timestamp,
                    filesystem_limit,
                    filesystem_cursor,
                    deadline_reached,
                    cancel_on_cancellation=stop_requested.set,
                )
            run_candidates = [
                entry.run_candidate
                for entry in scanned_entries
                if entry.run_candidate is not None
            ]
            referenced_paths = (
                await self._batch_referenced_paths(run_candidates)
                if run_candidates
                else set()
            )
            snapshot_value: set[tuple[str, str, str]] | None = None
            snapshot_loaded = False

            async def initial_active_check(identity: _RunIdentity) -> bool:
                nonlocal snapshot_value, snapshot_loaded
                if self._active_runs_snapshot is not None:
                    if not snapshot_loaded:
                        snapshot_value = await self._active_runs_snapshot()
                        snapshot_loaded = True
                    assert snapshot_value is not None
                    return (
                        identity.project,
                        identity.job_name,
                        identity.run_id,
                    ) in snapshot_value
                return await self._active(identity)

            completed_entries = 0
            for index, entry in enumerate(scanned_entries):
                if index and deadline_reached():
                    break
                blocking_stop_reached = (
                    stop_requested.is_set if index == 0 else deadline_reached
                )
                completed = await self._reconcile_scanned_entry(
                    entry,
                    state=state,
                    cutoff_timestamp=cutoff_timestamp,
                    dry_run=dry_run,
                    blocking_stop_reached=blocking_stop_reached,
                    stop_blocking_work=stop_requested.set,
                    referenced_paths=referenced_paths,
                    initial_active_check=initial_active_check,
                )
                if not completed:
                    break
                state.inc("filesystem_entries_inspected", entry.entries_inspected)
                state.inc("filesystem_run_directories_inspected", entry.run_dirs_inspected)
                state.inc("malformed_entries_ignored", entry.malformed_entries)
                if entry.scan_failure is not None:
                    state.operation_failures.append(entry.scan_failure)
                completed_entries += 1
                next_filesystem_cursor = entry.cursor
            filesystem_exhausted = (
                scan_exhausted and completed_entries == len(scanned_entries)
            )
            if filesystem_exhausted:
                next_filesystem_cursor = None

        if metadata_limit or filesystem_limit:
            await self._save_reconciliation_cursors(
                next_metadata_cursor,
                next_filesystem_cursor,
            )
        return state.report(
            dry_run=dry_run,
            metadata_scan_exhausted=metadata_exhausted,
            filesystem_scan_exhausted=filesystem_exhausted,
        )

    async def delete_expired(
        self,
        retention_days: int,
        *,
        limit: int = _DEFAULT_CLEANUP_BATCH_SIZE,
    ) -> int:
        """Delete one deterministic bounded batch older than the retention window."""

        if retention_days < 1:
            raise ValueError("result retention days must be positive")
        if limit < 1:
            raise ValueError("result cleanup limit must be positive")
        cutoff = (utc_now() - timedelta(days=retention_days)).isoformat()
        return await self._delete_retention_batch(
            _EXPIRED_RESULTS_QUERY,
            (cutoff,),
            limit=limit,
        )

    async def prune_excess_per_job(
        self,
        max_results_per_job: int,
        *,
        limit: int = _DEFAULT_CLEANUP_BATCH_SIZE,
    ) -> int:
        """Delete one deterministic bounded batch exceeding the per-job limit."""

        if max_results_per_job < 1:
            raise ValueError("maximum results per job must be positive")
        if limit < 1:
            raise ValueError("result cleanup limit must be positive")
        return await self._delete_retention_batch(
            _EXCESS_RESULTS_PER_JOB_QUERY,
            (max_results_per_job, max_results_per_job),
            limit=limit,
        )

    async def summarize_cleanup_backlog(
        self,
        *,
        expired_before: datetime,
        max_results_per_job: int,
    ) -> dict[str, CleanupBacklogSnapshot]:
        """Return exact result-retention backlog using cleanup predicates."""

        async with get_db("results_meta.db", readonly=True) as db:
            expired_cursor = await db.execute(
                """SELECT COUNT(*) AS eligible_count,
                          MIN(created_at) AS oldest_eligible_at
                   FROM results_meta
                   WHERE created_at < ?""",
                (fmt_dt(expired_before),),
            )
            expired_row = await expired_cursor.fetchone()
            excess_cursor = await db.execute(
                """SELECT COUNT(*) AS eligible_count,
                          MIN(created_at) AS oldest_eligible_at
                   FROM (
                       SELECT r.created_at,
                              ROW_NUMBER() OVER (
                                  PARTITION BY r.job_id
                                  ORDER BY r.created_at DESC, r.id DESC
                              ) AS rn
                       FROM (
                           SELECT job_id FROM results_meta
                           GROUP BY job_id
                           HAVING COUNT(*) > ?
                       ) AS over_cap
                       CROSS JOIN results_meta AS r ON r.job_id = over_cap.job_id
                   )
                   WHERE rn > ?""",
                (max_results_per_job, max_results_per_job),
            )
            excess_row = await excess_cursor.fetchone()
        assert expired_row is not None and excess_row is not None
        return {
            "expired_results": CleanupBacklogSnapshot(
                int(expired_row["eligible_count"]),
                parse_dt(expired_row["oldest_eligible_at"]),
            ),
            "excess_results": CleanupBacklogSnapshot(
                int(excess_row["eligible_count"]),
                parse_dt(excess_row["oldest_eligible_at"]),
            ),
        }
