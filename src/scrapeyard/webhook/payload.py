"""Webhook payload construction and firing logic."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from scrapeyard.config.schema import ScrapeConfig, WebhookConfig
from scrapeyard.engine.url_guard import redact_sensitive_mapping
from scrapeyard.models.job import JobStatus
from scrapeyard.storage.webhook_outbox import WebhookDeliveryCreate

_DELIVERY_ID_PREFIX = "whv1_"
_DELIVERY_ID_DOMAIN = b"scrapeyard:webhook-delivery:v1"


def should_fire(config: WebhookConfig, status: JobStatus) -> bool:
    """Return True if the webhook should fire for the given job status."""
    return any(s.value == status.value for s in config.on)


def deterministic_delivery_id(
    *,
    job_id: str,
    run_id: str | None,
    event: str,
) -> str:
    """Return the stable logical delivery ID for one job/run/event tuple.

    The versioned, length-delimited encoding prevents ambiguous field
    boundaries without incorporating webhook configuration or other secrets.
    """

    digest = hashlib.sha256()
    digest.update(_DELIVERY_ID_DOMAIN)
    for value in (job_id, run_id or "", event):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, byteorder="big"))
        digest.update(encoded)
    return f"{_DELIVERY_ID_PREFIX}{digest.hexdigest()}"


def build_webhook_payload(
    *,
    job_id: str,
    project: str,
    name: str,
    status: JobStatus,
    run_id: str | None,
    result_path: str | None,
    result_count: int | None,
    error_count: int,
    started_at: str,
    completed_at: str,
    config_hash: str | None = None,
) -> dict[str, Any]:
    """Construct the webhook POST body from job and run metadata.

    ``delivery_id`` is deterministic for the stable job/run/event tuple so
    receivers can deduplicate retries, restart replay, and repaired intent.
    """
    event = f"job.{status.value}"
    return {
        "delivery_id": deterministic_delivery_id(
            job_id=job_id,
            run_id=run_id,
            event=event,
        ),
        "event": event,
        "job_id": job_id,
        "project": project,
        "name": name,
        "status": status.value,
        "run_id": run_id,
        "result_path": result_path,
        "results_url": f"/results/{job_id}?run_id={run_id}&latest=false" if run_id else None,
        "result_count": result_count,
        "error_count": error_count,
        "started_at": started_at,
        "completed_at": completed_at,
        **({"config_hash": config_hash} if config_hash is not None else {}),
    }


def build_terminal_webhook_delivery(
    *,
    config: ScrapeConfig,
    job_id: str,
    status: JobStatus,
    run_id: str,
    result_path: str | None,
    result_count: int | None,
    error_count: int,
    started_at: datetime,
    completed_at: datetime,
    config_hash: str | None = None,
) -> WebhookDeliveryCreate | None:
    """Build required terminal intent from a persisted scrape configuration."""

    webhook = config.webhook
    if webhook is None or not should_fire(webhook, status):
        return None
    payload: dict[str, Any] = redact_sensitive_mapping(
        build_webhook_payload(
            job_id=job_id,
            project=config.project,
            name=config.name,
            status=status,
            run_id=run_id,
            result_path=result_path,
            result_count=result_count,
            error_count=error_count,
            started_at=started_at.isoformat(),
            completed_at=completed_at.isoformat(),
            config_hash=config_hash,
        ),
        secret_values=config.resolved_secret_values,
    )
    return WebhookDeliveryCreate(
        delivery_id=str(payload["delivery_id"]),
        job_id=job_id,
        run_id=run_id,
        event=str(payload["event"]),
        url=str(webhook.url),
        headers=dict(webhook.headers),
        timeout_seconds=float(webhook.timeout),
        payload=payload,
        next_attempt_at=completed_at,
    )
