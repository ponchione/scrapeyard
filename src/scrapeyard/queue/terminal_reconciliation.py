"""Repair durable webhook intent for terminal runs from persisted state."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass

from scrapeyard.common.time import utc_now
from scrapeyard.common.yaml import load_yaml_mapping
from scrapeyard.config.loader import load_config
from scrapeyard.config.schema import ScrapeConfig
from scrapeyard.storage.protocols import JobStore, ResultStore
from scrapeyard.storage.types import (
    ResultMetadata,
    TerminalIntentAction,
    TerminalWebhookCandidate,
)
from scrapeyard.webhook.payload import (
    build_terminal_webhook_delivery,
    deterministic_delivery_id,
    should_fire,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TerminalIntentReconciliationSummary:
    """Operational counts from one complete terminal-intent repair pass."""

    inspected: int = 0
    required: int = 0
    existing: int = 0
    repaired: int = 0
    not_required: int = 0
    race_noop: int = 0
    metadata_missing: int = 0
    parent_converged: int = 0


class TerminalIntentReconciliationError(RuntimeError):
    """Raised after a full batch when some run's intent could not be determined or saved."""

    def __init__(
        self,
        message: str,
        *,
        summary: TerminalIntentReconciliationSummary | None = None,
    ) -> None:
        super().__init__(message)
        self.summary: TerminalIntentReconciliationSummary = (
            summary or TerminalIntentReconciliationSummary()
        )


def _log_candidate(
    level: int,
    message: str,
    candidate: TerminalWebhookCandidate,
    *,
    event: str,
    delivery_id: str,
    action: str,
    error_type: str | None = None,
) -> None:
    error_part = f" error_type={error_type}" if error_type is not None else ""
    logger.log(
        level,
        "%s job_id=%s run_id=%s event=%s delivery_id=%s "
        "terminal_status=%s recovery_action=%s%s",
        message,
        candidate.job_id,
        candidate.run_id,
        event,
        delivery_id,
        candidate.status.value,
        action,
        error_part,
    )


async def _load_result_metadata(
    result_store: ResultStore,
    candidate: TerminalWebhookCandidate,
    *,
    event: str,
    delivery_id: str,
) -> tuple[ResultMetadata | None, bool]:
    try:
        metadata = await result_store.get_result_metadata(
            candidate.job_id,
            candidate.run_id,
        )
    except Exception as exc:
        _log_candidate(
            logging.WARNING,
            "Terminal webhook result metadata unavailable",
            candidate,
            event=event,
            delivery_id=delivery_id,
            action="fallback_to_jobs_db",
            error_type=type(exc).__name__,
        )
        return None, True
    if metadata is None:
        _log_candidate(
            logging.WARNING,
            "Terminal webhook result metadata missing",
            candidate,
            event=event,
            delivery_id=delivery_id,
            action="fallback_to_jobs_db",
        )
        return None, True
    return metadata, False


def _declares_webhook(config_yaml: str) -> bool:
    """Whether raw YAML has a ``webhook`` block; YAML that cannot be read counts as one."""
    try:
        return load_yaml_mapping(config_yaml).get("webhook") is not None
    except Exception:
        return True


async def _load_terminal_config(
    candidate: TerminalWebhookCandidate,
    *,
    event: str,
    delivery_id: str,
) -> ScrapeConfig | None:
    """Load the run's config, or ``None`` when it declares no webhook.

    A config can stop loading after the run ends, for example when a referenced
    deployment secret is removed or validation tightens. Without a ``webhook``
    block no delivery could ever be owed, so the run reconciles as not required
    without full config validation or secret resolution. Runs that declare a
    webhook (or whose YAML cannot be parsed) still load the full config and
    fail closed.
    """
    if not await asyncio.to_thread(_declares_webhook, candidate.config_yaml):
        return None
    return await asyncio.to_thread(load_config, candidate.config_yaml)


async def reconcile_terminal_webhook_intents(
    *,
    job_store: JobStore,
    result_store: ResultStore,
    batch_size: int | None = None,
) -> TerminalIntentReconciliationSummary:
    """Ensure every applicable terminal run has one logical durable intent.

    Applicability comes from the immutable YAML snapshot persisted with the run.
    Its SHA-256 must match the hash captured by the same run. Legacy rows can
    fall back to the parent only when startup migration can prove the hash.
    Result metadata is optional enrichment and never gates intent creation.
    """

    candidates = (
        await job_store.list_terminal_webhook_candidates()
        if batch_size is None
        else await job_store.list_terminal_webhook_candidates(limit=batch_size)
    )
    counts = {
        "required": 0,
        "existing": 0,
        "repaired": 0,
        "not_required": 0,
        "race_noop": 0,
        "metadata_missing": 0,
        "parent_converged": 0,
    }
    first_failure: tuple[TerminalWebhookCandidate, Exception] | None = None

    for candidate in candidates:
        event = f"job.{candidate.status.value}"
        delivery_id = deterministic_delivery_id(
            job_id=candidate.job_id,
            run_id=candidate.run_id,
            event=event,
        )

        def _log(
            level: int,
            message: str,
            action: str,
            *,
            log_delivery_id: str = delivery_id,
            error_type: str | None = None,
            _candidate: TerminalWebhookCandidate = candidate,
            _event: str = event,
        ) -> None:
            _log_candidate(
                level, message, _candidate,
                event=_event, delivery_id=log_delivery_id, action=action, error_type=error_type,
            )

        _log(logging.INFO, "Terminal webhook run inspected", "inspect_terminal_run")
        try:
            delivery = None
            if candidate.existing_delivery_id is not None:
                counts["required"] += 1
            else:
                persisted_hash = hashlib.sha256(candidate.config_yaml.encode()).hexdigest()
                if persisted_hash != candidate.config_hash:
                    raise ValueError(
                        "Persisted job config no longer matches the terminal run config hash"
                    )
                config = await _load_terminal_config(candidate, event=event, delivery_id=delivery_id)
                if (
                    config is not None
                    and config.webhook is not None
                    and should_fire(config.webhook, candidate.status)
                ):
                    counts["required"] += 1
                    metadata, metadata_missing = await _load_result_metadata(
                        result_store, candidate, event=event, delivery_id=delivery_id,
                    )
                    counts["metadata_missing"] += int(metadata_missing)
                    delivery = build_terminal_webhook_delivery(
                        config=config,
                        config_hash=candidate.config_hash,
                        job_id=candidate.job_id,
                        status=candidate.status,
                        run_id=candidate.run_id,
                        result_path=None if metadata is None else metadata.file_path,
                        result_count=(
                            candidate.record_count
                            if metadata is None or metadata.record_count is None
                            else metadata.record_count
                        ),
                        error_count=candidate.error_count,
                        started_at=candidate.started_at,
                        completed_at=candidate.completed_at or candidate.heartbeat_at,
                    )

            result = await job_store.reconcile_terminal_webhook_candidate(candidate, delivery)
            counts["parent_converged"] += int(result.parent_converged)

            if result.action is TerminalIntentAction.created:
                counts["repaired"] += 1
                _log(
                    logging.WARNING, "Terminal webhook missing intent repaired",
                    "missing_intent_repaired", log_delivery_id=result.delivery_id or delivery_id,
                )
            elif result.action is TerminalIntentAction.existing:
                counts["existing"] += 1
                _log(
                    logging.INFO, "Terminal webhook intent already exists",
                    "existing_tombstone_noop" if candidate.existing_delivery_scrubbed_at is not None else "existing_intent_noop",
                    log_delivery_id=result.delivery_id or candidate.existing_delivery_id or delivery_id,
                )
            elif result.action is TerminalIntentAction.not_required:
                counts["not_required"] += 1
                _log(logging.INFO, "Terminal webhook intent not required", "config_not_applicable_noop")
            else:
                counts["race_noop"] += 1
                _log(
                    logging.INFO, "Terminal webhook reconciliation CAS no-op",
                    "existing_intent_race_noop" if candidate.existing_delivery_id is not None else "ownership_or_config_race_noop",
                )
        except Exception as exc:
            _log(
                logging.ERROR, "Terminal webhook reconciliation failed",
                "continue_recovery_pass", error_type=type(exc).__name__,
            )
            if first_failure is None:
                first_failure = candidate, exc
            try:
                marked = await job_store.mark_terminal_webhook_reconciliation_failure(
                    candidate.job_id,
                    candidate.run_id,
                    utc_now(),
                )
            except Exception as mark_exc:
                logger.error(
                    "Terminal webhook reconciliation failure ordering could not be "
                    "persisted job_id=%s run_id=%s error_type=%s",
                    candidate.job_id,
                    candidate.run_id,
                    type(mark_exc).__name__,
                )
            else:
                logger.info(
                    "Terminal webhook reconciliation retry ordered job_id=%s "
                    "run_id=%s persisted=%s",
                    candidate.job_id,
                    candidate.run_id,
                    marked,
                )

    summary = TerminalIntentReconciliationSummary(
        inspected=len(candidates),
        **counts,
    )
    logger.info(
        "Terminal webhook reconciliation finished "
        "inspected_count=%s required_count=%s existing_count=%s "
        "repaired_count=%s not_required_count=%s race_noop_count=%s "
        "metadata_missing_count=%s parent_converged_count=%s "
        "recovery_action=reconciliation_complete",
        summary.inspected,
        summary.required,
        summary.existing,
        summary.repaired,
        summary.not_required,
        summary.race_noop,
        summary.metadata_missing,
        summary.parent_converged,
    )
    if first_failure is not None:
        failed_candidate, failure = first_failure
        raise TerminalIntentReconciliationError(
            "Terminal webhook intent reconciliation failed after inspecting the full batch "
            f"for job_id={failed_candidate.job_id!r} run_id={failed_candidate.run_id!r}",
            summary=summary,
        ) from failure
    return summary
