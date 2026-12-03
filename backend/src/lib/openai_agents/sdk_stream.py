"""Ownership of SDK event streams consumed by specialist and planner runs."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing

from agents import RunResultStreaming, StreamEvent
from websockets.exceptions import ConnectionClosedError

logger = logging.getLogger(__name__)


async def owned_sdk_events(result: RunResultStreaming) -> AsyncGenerator[StreamEvent, None]:
    """Finish SDK teardown before returning control to the owner of the provider."""
    async with aclosing(result.stream_events()) as events:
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
                logger.debug("WebSocket closed while stopping the SDK run")
            raise
