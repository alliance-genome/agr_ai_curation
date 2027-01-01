"""Emit committed review facts into the existing durable TraceReview timeline."""

from collections.abc import Mapping
import logging
import os
import re
import traceback

from sqlalchemy import event

from src.lib.validation_history import store

logger = logging.getLogger(__name__)

_SAFE_IDENTIFIER_CHARS = re.compile(r"^[A-Za-z0-9_.:/-]+$")
_SQLSTATE_PATTERN = re.compile(r"^[0-9A-Z]{5}$")
# Match sentry._SAFE_TRACE_TEXT_PATTERN ceiling (100 chars) while respecting configured context cap.
_SENTRY_TRACE_TEXT_CEILING = 100


def _identifier_max_chars() -> int:
    from src.lib.openai_agents.config import (
        get_runtime_observability_context_value_max_chars,
    )

    configured = int(get_runtime_observability_context_value_max_chars())
    return max(1, min(_SENTRY_TRACE_TEXT_CEILING, configured))


def _safe_identifier(value, *, max_chars: int | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    limit = _identifier_max_chars() if max_chars is None else max_chars
    if not text or len(text) > limit or not _SAFE_IDENTIFIER_CHARS.fullmatch(text):
        return None
    from src.lib.security.redaction import redact_secrets

    if redact_secrets(text) != text:
        return None
    return text


def _safe_sqlstate(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    if not _SQLSTATE_PATTERN.fullmatch(text):
        return None
    return text


def _normalize_frame_path(filename: str, *, max_chars: int) -> str | None:
    normalized = str(filename or "").replace("\\", "/")
    if "/src/" in normalized:
        candidate = "src/" + normalized.split("/src/", 1)[1]
    elif "/site-packages/" in normalized:
        candidate = "site-packages/" + normalized.split("/site-packages/", 1)[1]
    else:
        candidate = os.path.basename(normalized)
    candidate = candidate[-max_chars:]
    return _safe_identifier(candidate, max_chars=max_chars) or _safe_identifier(
        os.path.basename(normalized)[-max_chars:], max_chars=max_chars
    )


def _normalize_func_name(name: str, *, max_chars: int) -> str | None:
    cleaned = str(name or "").strip().replace("<", "").replace(">", "")
    return _safe_identifier(cleaned[-max_chars:], max_chars=max_chars)


def _root_traceback(error: BaseException):
    from agents import UserError

    current: BaseException | None = error
    seen: set[int] = set()
    chosen = error.__traceback__
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        if current.__traceback__ is not None:
            chosen = current.__traceback__
        if not isinstance(current, UserError):
            break
        current = current.__cause__ or current.__context__
    return chosen


def sanitized_failure_diagnostics(error: BaseException) -> dict:
    """Extract structural, secret-free diagnostic metadata from an operational failure.

    Never includes raw exception messages, SQL parameters, credentials, or
    record/document text.
    """
    from src.lib.openai_agents.config import get_sentry_structured_error_max_entries

    max_entries = max(1, int(get_sentry_structured_error_max_entries()))
    max_chars = _identifier_max_chars()
    diagnostics: dict = {
        "exception_type": type(error).__name__,
    }
    module_name = _safe_identifier(type(error).__module__, max_chars=max_chars)
    if module_name is not None:
        diagnostics["exception_module"] = module_name

    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while isinstance(current, BaseException) and id(current) not in seen and len(chain) <= max_entries:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__

    if len(chain) > 1:
        cause_types = [
            name
            for link in chain[1 : max_entries + 1]
            if (
                name := _safe_identifier(
                    f"{type(link).__module__}.{type(link).__name__}", max_chars=max_chars
                )
                or _safe_identifier(type(link).__name__, max_chars=max_chars)
            )
            is not None
        ]
        if cause_types:
            diagnostics["cause_types"] = cause_types

    for link in chain:
        response = getattr(link, "response", None)
        if isinstance(response, Mapping):
            err_block = response.get("Error")
            if "error_code" not in diagnostics and isinstance(err_block, Mapping):
                code = _safe_identifier(err_block.get("Code"), max_chars=max_chars)
                if code is not None:
                    diagnostics["error_code"] = code
            meta_block = response.get("ResponseMetadata")
            if "http_status" not in diagnostics and isinstance(meta_block, Mapping):
                status = meta_block.get("HTTPStatusCode")
                if type(status) is int:
                    diagnostics["http_status"] = status
        elif "http_status" not in diagnostics:
            status = getattr(response, "status_code", None)
            if type(status) is int:
                diagnostics["http_status"] = status

        if "provider_operation" not in diagnostics:
            op_name = _safe_identifier(
                getattr(link, "operation_name", None), max_chars=max_chars
            )
            if op_name is not None:
                diagnostics["provider_operation"] = op_name

        if "http_status" not in diagnostics:
            status = getattr(link, "status_code", None)
            if type(status) is int:
                diagnostics["http_status"] = status

        if "error_code" not in diagnostics:
            code = _safe_identifier(getattr(link, "code", None), max_chars=max_chars)
            if code is not None:
                diagnostics["error_code"] = code

        orig = getattr(link, "orig", None)
        if "db_error_type" not in diagnostics and isinstance(orig, BaseException):
            db_type = _safe_identifier(type(orig).__name__, max_chars=max_chars)
            if db_type is not None:
                diagnostics["db_error_type"] = db_type
        if "sqlstate" not in diagnostics:
            sqlstate = _safe_sqlstate(
                getattr(orig, "pgcode", None) or getattr(link, "pgcode", None)
            )
            if sqlstate is not None:
                diagnostics["sqlstate"] = sqlstate

        if "errno" not in diagnostics and isinstance(link, OSError):
            if type(link.errno) is int:
                diagnostics["errno"] = link.errno

    tb = _root_traceback(error)
    if tb is not None:
        raw_frames = traceback.extract_tb(tb)[-max_entries:]
        sanitized_frames = []
        last_origin = None
        for frame in raw_frames:
            rel_path = _normalize_frame_path(frame.filename, max_chars=max_chars)
            func_name = _normalize_func_name(frame.name, max_chars=max_chars)
            lineno = frame.lineno if type(frame.lineno) is int else None
            if rel_path is not None:
                last_origin = (rel_path, func_name, lineno)
                parts = [rel_path]
                if lineno is not None:
                    parts.append(str(lineno))
                if func_name is not None:
                    parts.append(func_name)
                frame_label = _safe_identifier(":".join(parts)[-max_chars:], max_chars=max_chars)
                if frame_label is not None:
                    sanitized_frames.append(frame_label)
        if last_origin is not None:
            origin_file, origin_function, origin_line = last_origin
            diagnostics["origin_file"] = origin_file
            if origin_function is not None:
                diagnostics["origin_function"] = origin_function
            if origin_line is not None:
                diagnostics["origin_line"] = origin_line
        if sanitized_frames:
            diagnostics["traceback_frames"] = sanitized_frames

    return diagnostics


def report_operational_failure(error, *, operation="execute_review_work", **details):
    """One sanitized owner; expected review stops and scientific outcomes never call this.

    details are report_runtime_exception's tags, context and fingerprint: structural
    names and identifiers only, never record or document content.
    """
    from src.lib.observability.runtime import report_runtime_exception

    from agents import UserError

    diagnostics = sanitized_failure_diagnostics(error)
    original = error
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "_ai_curation_sentry_captured", False):
            return diagnostics
        # SDK tool wrappers carry the same fault; a new failure during handling
        # is a separate report even when its cause was already captured.
        if not isinstance(error, UserError):
            break
        error = error.__cause__ or error.__context__
    error = original

    error_code = diagnostics.get("error_code")
    provider_operation = diagnostics.get("provider_operation")
    if error_code and provider_operation:
        summary = f"{type(error).__name__}: {error_code} on {provider_operation}"
    elif error_code:
        summary = f"{type(error).__name__}: {error_code}"
    else:
        summary = type(error).__name__
    message = f"Validation review operational failure ({summary})"

    logger.error(
        "%s [operation=%s diagnostics=%s]",
        message,
        operation,
        diagnostics,
        extra={"sentry_skip_event": True},
    )

    caller_context = details.get("context")
    merged_context = {
        **diagnostics,
        **(dict(caller_context) if isinstance(caller_context, Mapping) else {}),
    }
    report_details = {**details, "context": merged_context}

    source_tb = _root_traceback(error)
    try:
        raise RuntimeError(message) from None
    except RuntimeError as safe:
        safe.__context__ = None
        safe.__cause__ = None
        if source_tb is not None:
            safe = safe.with_traceback(source_tb)
        captured = report_runtime_exception(
            safe, component="validation_review", operation=operation, **report_details
        )
    if captured:
        error._ai_curation_sentry_captured = True
    return diagnostics


def report_discarded_task_failure(task, propagated_error):
    """Report an independent child failure while preserving the owner's outcome."""
    from .stops import review_stop

    if not task.done() or task.cancelled():
        return
    error = task.exception()
    if (
        isinstance(error, Exception)
        and error is not propagated_error
        and review_stop(error) is None
    ):
        try:
            report_operational_failure(error)
        except Exception:
            logger.warning(
                "Failed to report discarded review task failure",
                extra={"sentry_skip_event": True},
            )


def append_fact(db, artifact_id, **kwargs):
    fact = store._append(db, artifact_id, **kwargs)
    events = db.info.setdefault("validation_review_events", {})
    events[fact.id] = {
        "artifact_id": artifact_id,
        "fact_id": fact.id,
        "sha256": fact.body_sha,
        "kind": fact.kind,
        "parent_id": fact.parent_id,
        "operation_id": fact.operation_id,
        # Read only, after commit; a copy of a multi-megabyte plan would only add time.
        "content": store._shared_content(db, fact),
    }
    if not db.info.get("validation_review_listeners"):
        db.info["validation_review_listeners"] = True

        @event.listens_for(db, "after_commit")
        def committed(session):
            from src.lib.openai_agents.extraction_trace_events import (
                write_extraction_trace_event,
            )

            pending = session.info.pop("validation_review_events", {})
            for value in pending.values():
                write_extraction_trace_event(
                    event_type="validation_review." + value["kind"],
                    output_summary=value,
                    metadata={
                        "review_fact_id": value["fact_id"],
                        "review_artifact_id": value["artifact_id"],
                    },
                )

        @event.listens_for(db, "after_rollback")
        def rolled_back(session):
            session.info.pop("validation_review_events", None)

    return fact
