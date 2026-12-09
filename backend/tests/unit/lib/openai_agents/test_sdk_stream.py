"""Reporting at the point where a departing reader drains a failed SDK run."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sentry_sdk
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from src.lib.observability import runtime
from src.lib.openai_agents.sdk_stream import owned_sdk_events


def _stream_with_undelivered_close():
    async def events():
        yield "started"
        raise ConnectionClosedError(Close(1011, "fake-private-close-reason"), None)

    return owned_sdk_events(SimpleNamespace(
        stream_events=events, is_complete=True, run_loop_task=SimpleNamespace(cancelling=lambda: 0),
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("sentry_error_events", [None, logging.ERROR], indirect=True,
                         ids=["log-promotion-off", "log-promotion-on"])
async def test_undelivered_close_reports_once(sentry_error_events, caplog):
    def add_request(event, hint):
        event["request"] = {"url": "https://example.invalid/fake-private-request"}
        return event

    sentry_sdk.get_isolation_scope().add_event_processor(add_request)
    stream = _stream_with_undelivered_close()
    await anext(stream)
    await stream.aclose()

    error_log, = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert error_log.sentry_skip_event is True
    event, = sentry_error_events
    assert event["tags"]["operation"] == "undelivered_websocket_failure"
    exception, = event["exception"]["values"]
    assert exception["value"] == "SDK WebSocket connection failed before the stream stopped"
    assert "request" not in event
    assert "fake-private-request" not in str(event)
    assert "fake-private-close-reason" not in str(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_type", [asyncio.CancelledError, GeneratorExit])
async def test_reporter_failure_preserves_original_stop(monkeypatch, caplog, stop_type):
    reporter = Mock(side_effect=RuntimeError("fake-private-reporter-detail"))
    monkeypatch.setattr(runtime, "report_runtime_exception", reporter)
    stream = _stream_with_undelivered_close()
    await anext(stream)
    stop = stop_type()
    with pytest.raises(stop_type) as caught:
        await stream.athrow(stop)

    assert caught.value is stop
    reporter.assert_called_once()
    assert "fake-private-reporter-detail" not in caplog.text
