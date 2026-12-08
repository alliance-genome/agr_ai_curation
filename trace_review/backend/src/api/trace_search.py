"""Request validation and provider error handling shared by the trace search APIs."""
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from fastapi import HTTPException

from ..observability import report_failure
from ..services.trace_extractor import TraceExtractor


logger = logging.getLogger(__name__)


def parse_optional_datetime(value: str | None, param_name: str) -> datetime | None:
    if value is None:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {param_name}; expected ISO 8601 timestamp",
        ) from None


@contextmanager
def search_provider(source: str, *, effective_source: str) -> Iterator[TraceExtractor]:
    """Report search failures once and distinguish configuration from upstream errors."""
    extractor = None
    try:
        extractor = TraceExtractor(source=effective_source)
        yield extractor
    except Exception as exc:
        logger.error("Langfuse trace search failed (%s)", type(exc).__name__)
        report_failure("search", source=source)
        if extractor is None and isinstance(exc, ValueError):
            raise HTTPException(
                status_code=503, detail="Trace provider configuration is unavailable.",
            ) from None
        raise HTTPException(status_code=502, detail="Unable to search Langfuse traces.") from None
