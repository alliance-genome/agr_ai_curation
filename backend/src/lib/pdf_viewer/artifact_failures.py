"""Sanitized diagnostics for ready paper files with missing or invalid artifacts."""

import logging

from src.lib.observability import runtime

logger = logging.getLogger(__name__)


def report_ready_artifact_failure(operation: str, message: str, *, exception_type: str | None = None) -> None:
    """Report a verified storage failure using only fixed codes, messages, and the error class."""
    logger.warning(message, extra={"sentry_skip_event": True})
    try:
        runtime.report_runtime_exception(
            runtime.sanitized_runtime_error(message),
            component="pdf_viewer",
            operation=operation,
            include_request=False,
            context={"exception_type": exception_type} if exception_type is not None else {},
        )
    except Exception:
        logger.warning("Failed to report PDF viewer artifact failure", extra={"sentry_skip_event": True})
