"""Structured logging configuration with rotating file handler."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from logging.handlers import RotatingFileHandler


class _JsonFormatter(logging.Formatter):
    """Produce valid JSON log lines regardless of message content.

    Uses ``json.dumps`` to properly escape quotes, backslashes, newlines,
    and other special characters that would break hand-crafted JSON templates.
    """

    def __init__(self) -> None:
        super().__init__(datefmt="%Y-%m-%dT%H:%M:%S")
        self._redact: Callable[[str], str] | None = None

    def format(self, record: logging.LogRecord) -> str:
        # Let the base class handle %(message)s interpolation and exception info.
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            message = f"{message}\n{record.exc_text}"
        if record.stack_info:
            message = f"{message}\n{record.stack_info}"
        # This formatter is the final defense for third-party exceptions emitted
        # while a run-scoped deployment-secret redaction context is active.
        redact = self._redact
        if redact is None:
            from scrapeyard.engine.url_guard import redact_userinfo_in_text

            self._redact = redact = redact_userinfo_in_text

        message = redact(message)
        return json.dumps(
            {
                "time": self.formatTime(record, self.datefmt),
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            },
            ensure_ascii=False,
        )


def _resolve_log_level(log_level: str) -> int:
    """Convert a configured log-level name into a stdlib logging level."""
    normalized = log_level.strip().upper()
    level = getattr(logging, normalized, None)
    if not isinstance(level, int):
        raise ValueError(f"Invalid SCRAPEYARD_LOG_LEVEL: {log_level!r}")
    return level


def setup_logging(log_dir: str, log_level: str = "INFO") -> None:
    """Configure structured JSON logging once per process."""
    root = logging.getLogger()
    if getattr(root, "_scrapeyard_logging_initialized", False):
        return

    os.makedirs(log_dir, exist_ok=True)

    fmt = _JsonFormatter()
    root.setLevel(_resolve_log_level(log_level))

    # Scrapling installs a plaintext StreamHandler during import while also
    # propagating records to the root logger.  Remove that dependency-owned
    # output path so URLs and referrers pass through our redacting formatter
    # exactly once.
    scrapling_logger = logging.getLogger("scrapling")
    scrapling_logger.handlers.clear()
    scrapling_logger.propagate = True

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    file_handler = RotatingFileHandler(
        os.path.join(log_dir, "scrapeyard.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    setattr(root, "_scrapeyard_logging_initialized", True)  # noqa: B010
