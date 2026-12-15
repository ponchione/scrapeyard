"""Storage type aliases backed by the concrete SQLite and local stores."""

from __future__ import annotations

from scrapeyard.storage.error_store import SQLiteErrorStore as ErrorStore
from scrapeyard.storage.job_store import SQLiteJobStore as JobStore
from scrapeyard.storage.result_store import LocalResultStore as ResultStore
from scrapeyard.storage.webhook_outbox import SQLiteWebhookOutboxStore as WebhookOutboxStore

__all__ = [
    "ErrorStore",
    "JobStore",
    "ResultStore",
    "WebhookOutboxStore",
]
