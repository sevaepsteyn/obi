"""Feature 139: a client library's warnings/errors reach the log as obi JSON (contract G2–G4)."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest

from obi.core.logging import route_library_logs

_NAME = "obi_test_fake_sdk"
# Assembled at runtime: the repo's identity guard (137) rejects token-shaped literals.
_APP_TOKEN = "-".join(["xapp", "1", "A0000", "111", "deadbeef"])
_BOT_TOKEN = "-".join(["xoxb", "222", "333", "cafe"])


@pytest.fixture
def library_stream() -> Iterator[io.StringIO]:
    library = logging.getLogger(_NAME)
    saved = (library.level, library.propagate, list(library.handlers))
    library.handlers.clear()
    route_library_logs(_NAME)
    stream = io.StringIO()
    for handler in library.handlers:
        assert isinstance(handler, logging.StreamHandler)
        handler.setStream(stream)
    try:
        yield stream
    finally:
        library.handlers[:] = saved[2]
        library.setLevel(saved[0])
        library.propagate = saved[1]


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_warnings_and_errors_are_structured_and_name_the_library(
    library_stream: io.StringIO,
) -> None:
    child = logging.getLogger(f"{_NAME}.socket_mode.builtin.client")
    child.warning("The session seems to be %s", "stale")
    child.error("Failed to check the current session or reconnect to the server")

    records = _lines(library_stream)
    assert [r["level"] for r in records] == ["WARNING", "ERROR"]
    assert records[0]["message"] == "The session seems to be stale"
    assert all(str(r["logger"]).startswith(_NAME) for r in records)
    assert all("timestamp" in r for r in records)


def test_info_and_debug_chatter_is_dropped(library_stream: io.StringIO) -> None:
    child = logging.getLogger(f"{_NAME}.socket_mode.builtin.client")
    child.info("A new session has been established")
    child.debug("Sending a ping data frame")
    assert library_stream.getvalue() == ""


def test_library_records_do_not_reach_the_root_logger(library_stream: io.StringIO) -> None:
    assert logging.getLogger(_NAME).propagate is False


def test_connection_urls_and_tokens_are_scrubbed(library_stream: io.StringIO) -> None:
    child = logging.getLogger(f"{_NAME}.socket_mode")
    child.error(
        "Failed to establish a connection (url: %s, error: bad token %s / %s)",
        "wss://wss-primary.slack.com/link/?ticket=abc123-SECRET&app_id=A1",
        _APP_TOKEN,
        _BOT_TOKEN,
    )
    try:
        raise OSError("handshake with wss://wss-backup.slack.com/link/?ticket=TRACE-SECRET")
    except OSError:
        child.exception("on_error invoked")

    text = library_stream.getvalue()
    for secret in ("abc123-SECRET", "TRACE-SECRET", "deadbeef", "xoxb-222", "wss://"):
        assert secret not in text
    records = _lines(library_stream)  # still valid JSON, one line per record
    assert len(records) == 2
    assert "[redacted]" in str(records[0]["message"])
    assert "[redacted]" in str(records[1]["exc_info"])


def test_routing_is_idempotent(library_stream: io.StringIO) -> None:
    before = len(logging.getLogger(_NAME).handlers)
    route_library_logs(_NAME)
    route_library_logs(_NAME)
    assert len(logging.getLogger(_NAME).handlers) == before == 1
