"""Structured (JSON) diagnostic logging (Constitution Principle V).

Kept deliberately separate from the audit trail: logs are diagnostics, the audit trail is
the durable record of actions. Secrets are never logged — credentials are wrapped in
:class:`obi.core.config.Secret`, which masks itself in any string interpolation.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

_RESERVED = frozenset(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Surface any structured extras passed via logger.info(..., extra={...}).
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure and return the ``obi`` logger with a JSON formatter on stderr."""

    logger = logging.getLogger("obi")
    logger.setLevel(level)
    logger.propagate = False
    if not any(isinstance(h.formatter, JsonFormatter) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    return logger


# Credentials that could ride along in a client library's error text: the Socket Mode endpoint
# (its query string is a one-time connection ticket) and Slack token shapes.
_SECRET_SHAPES = re.compile(
    r"wss?://[^\s'\"<>)\\]+|xox[abeprs]-[A-Za-z0-9-]+|xapp-[A-Za-z0-9-]+", re.IGNORECASE
)


class _ScrubbedJsonFormatter(JsonFormatter):
    """:class:`JsonFormatter` whose output has credential-shaped substrings replaced.

    Applied to the finished line so the message, the extras and any traceback are all covered.
    """

    def format(self, record: logging.LogRecord) -> str:
        return _SECRET_SHAPES.sub("[redacted]", super().format(record))


def route_library_logs(name: str, level: int = logging.WARNING) -> logging.Logger:
    """Send a third-party library's log records at ``level``+ to stderr in obi's JSON format.

    feature 139: obi's own logger does not propagate and nothing configures the root logger, so
    a library's records were at best printed unstructured and at worst invisible — the Slack
    client's failed reconnects left no trace in slack.log. The record keeps the library's logger
    name (``slack_sdk.socket_mode…``), which is how to tell its lines from obi's. Each line is
    scrubbed of connection URLs and token shapes. Idempotent.
    """

    library = logging.getLogger(name)
    library.setLevel(level)
    library.propagate = False
    if not any(isinstance(h.formatter, JsonFormatter) for h in library.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(_ScrubbedJsonFormatter())
        library.addHandler(handler)
    return library
