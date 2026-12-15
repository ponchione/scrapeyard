"""Tests for scrapeyard.common.logging — JSON formatter correctness."""

import io
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from scrapling.engines.toolbelt.custom import Response

from scrapeyard.common.logging import setup_logging
from scrapeyard.common.run_threads import RunThreadPool
from scrapeyard.config.schema import TargetConfig
from scrapeyard.engine.adaptive_diagnostics import log_adaptive_selector_gap
from scrapeyard.engine.url_guard import (
    activate_deployment_secret_redaction,
    reset_deployment_secret_redaction,
)


@pytest.fixture()
def isolated_root_logging() -> Iterator[tuple[logging.Logger, logging.Logger]]:
    root = logging.getLogger()
    scrapling_logger = logging.getLogger("scrapling")
    original_root_handlers = list(root.handlers)
    original_scrapling_handlers = list(scrapling_logger.handlers)
    original_propagate = scrapling_logger.propagate
    original_initialized = getattr(root, "_scrapeyard_logging_initialized", None)
    try:
        root.handlers.clear()
        if hasattr(root, "_scrapeyard_logging_initialized"):
            delattr(root, "_scrapeyard_logging_initialized")
        yield root, scrapling_logger
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = original_root_handlers
        scrapling_logger.handlers[:] = original_scrapling_handlers
        scrapling_logger.propagate = original_propagate
        if original_initialized is None:
            if hasattr(root, "_scrapeyard_logging_initialized"):
                delattr(root, "_scrapeyard_logging_initialized")
        else:
            root._scrapeyard_logging_initialized = original_initialized


@pytest.fixture()
def json_formatter(tmp_path: Path, isolated_root_logging) -> logging.Formatter:
    """Install logging via setup_logging and return its configured JSON formatter."""
    root, _scrapling_logger = isolated_root_logging
    setup_logging(str(tmp_path))
    formatter = root.handlers[0].formatter
    assert formatter is not None
    return formatter


@pytest.mark.parametrize(
    "message",
    [
        "hello world",
        'key is "value"',
        "path\\to\\file",
        "line1\nline2\ttab",
        "prix: 42€ — résultat",
    ],
    ids=["plain", "quotes", "backslashes", "newlines", "unicode"],
)
def test_message_produces_valid_json(json_formatter: logging.Formatter, message: str):
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    parsed = json.loads(json_formatter.format(record))
    assert parsed["message"] == message
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "test.logger"
    assert "time" in parsed


def test_message_with_exc_info(json_formatter: logging.Formatter):
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="failed",
            args=(),
            exc_info=sys.exc_info(),
        )
    parsed = json.loads(json_formatter.format(record))
    assert "ValueError: boom" in parsed["message"]
    assert parsed["message"].startswith("failed\n")


def test_formatter_redacts_run_scoped_secret_from_exception_traceback(
    json_formatter: logging.Formatter,
):
    secret = "formatter-secret-sentinel"
    token = activate_deployment_secret_redaction((secret,))
    try:
        try:
            raise ValueError(secret)
        except ValueError:
            record = logging.LogRecord(
                name="test",
                level=logging.ERROR,
                pathname="test.py",
                lineno=1,
                msg="failed",
                args=(),
                exc_info=sys.exc_info(),
            )
        parsed = json.loads(json_formatter.format(record))
        assert secret not in parsed["message"]
        assert "ValueError: <redacted>" in parsed["message"]
    finally:
        reset_deployment_secret_redaction(token)


async def test_run_thread_pool_preserves_and_isolates_secret_redaction(
    json_formatter: logging.Formatter, monkeypatch, caplog
):
    first, second = "thread-secret-one", "thread-secret-two"
    target = TargetConfig(
        url=f"https://example.com/{first}/{second}",
        selectors={first: "h1", second: "h2"},
    )
    message = (
        f"Adaptive relocation check: url={target.url} "
        f"missing_selectors={first},{second}"
    )
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(json_formatter)
    logger = logging.getLogger("scrapeyard.engine.adaptive_diagnostics")
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    pool = RunThreadPool(max_workers=1)
    expected = []
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            # Reuse the same thread, then submit without any active secrets.
            for secrets in ((first,), (second,), ()):
                token = activate_deployment_secret_redaction(secrets)
                try:
                    log_adaptive_selector_gap(target, [])
                    await pool.run(log_adaptive_selector_gap, target, data=[])
                finally:
                    reset_deployment_secret_redaction(token)
                expected.append(message.replace(secrets[0], "<redacted>") if secrets else message)
    finally:
        pool.shutdown()
        handler.close()

    messages = [json.loads(line)["message"] for line in output.getvalue().splitlines()]
    assert messages[::2] == expected  # Direct calls establish the redaction baseline.
    assert messages[1::2] == expected  # Threaded calls must have identical isolation.


def test_setup_logging_removes_scrapling_plaintext_handler_and_redacts_once(
    tmp_path,
    capsys,
    isolated_root_logging,
):
    _root, scrapling_logger = isolated_root_logging
    plaintext = io.StringIO()
    dependency_handler = logging.StreamHandler(plaintext)
    scrapling_logger.handlers[:] = [dependency_handler]
    scrapling_logger.propagate = True

    setup_logging(str(tmp_path))
    Response(
        url="https://user:url-secret@example.com/?token=query-secret",
        text="<html></html>",
        body=b"<html></html>",
        status=200,
        reason="OK",
        cookies={},
        headers={},
        request_headers={
            "referer": "https://ref:referrer-secret@example.net/path"
        },
    )

    stderr = capsys.readouterr().err
    file_log = (tmp_path / "scrapeyard.log").read_text()
    combined = stderr + file_log
    assert "url-secret" not in combined
    assert "query-secret" not in combined
    assert "referrer-secret" not in combined
    assert len(stderr.splitlines()) == 1
    assert len(file_log.splitlines()) == 1
    assert plaintext.getvalue() == ""
