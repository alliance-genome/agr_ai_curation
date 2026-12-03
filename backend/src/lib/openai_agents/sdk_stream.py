"""Teardown of owned SDK event streams."""

import asyncio
import logging
from collections.abc import AsyncGenerator

from agents import RunResultStreaming, StreamEvent
from websockets.exceptions import ConnectionClosedError

logger = logging.getLogger(__name__)


def log_websocket_close_during_stop(result: RunResultStreaming) -> None:
    # SDK cancel() requests task cancellation only for a pending run. This
    # count stays zero if the run had already failed when its reader stopped.
    task = result.run_loop_task
    if task is not None and task.cancelling():
        logger.debug("WebSocket closed while stopping the SDK run")
    else:
        # The consumer is leaving, so it cannot report the undelivered failure.
        logger.error("SDK WebSocket connection failed before the stream stopped")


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
            log_websocket_close_during_stop(result)
        raise
