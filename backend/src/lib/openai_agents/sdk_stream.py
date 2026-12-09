"""Teardown of owned SDK event streams."""

import asyncio
import logging
from collections.abc import AsyncGenerator

from agents import RunResultStreaming, StreamEvent
from websockets.exceptions import ConnectionClosedError

from src.lib.observability import runtime

logger = logging.getLogger(__name__)


def handle_websocket_close_during_stop(result: RunResultStreaming) -> None:
    # SDK cancel() requests task cancellation only for a pending run. This
    # count stays zero if the run had already failed when its reader stopped.
    task = result.run_loop_task
    if task is not None and task.cancelling():
        logger.debug("WebSocket closed while stopping the SDK run")
        return

    # The consumer is leaving, so it cannot report the undelivered failure.
    message = "SDK WebSocket connection failed before the stream stopped"
    logger.error(message, extra={"sentry_skip_event": True})
    try:
        runtime.report_runtime_exception(
            runtime.sanitized_runtime_error(message),
            component="sdk_stream",
            operation="undelivered_websocket_failure",
            fingerprint=("undelivered_websocket_failure",),
            include_request=False,
        )
    except Exception:
        logger.warning("Failed to report SDK WebSocket failure", extra={"sentry_skip_event": True})


async def owned_sdk_events(result: RunResultStreaming) -> AsyncGenerator[StreamEvent, None]:
    """Finish SDK teardown before returning control to the owner of the provider."""
    events = result.stream_events()
    try:
        async for event in events:
            yield event
    except (asyncio.CancelledError, GeneratorExit) as stop:
        # Cancellation in the SDK queue reader already calls cancel(), but
        # exits that iterator without joining the run or cleaning up the model.
        if not result.is_complete:
            result.cancel()
        try:
            # On aclose the reader is suspended at its last yield. On task
            # cancellation it has already unwound, so resume draining the
            # same result with a new reader. The SDK joins its tasks here.
            drain = events if isinstance(stop, GeneratorExit) else result.stream_events()
            async for _ in drain:
                pass
        except ConnectionClosedError:
            handle_websocket_close_during_stop(result)
        raise
