"""Typed, authorized database reads for curator questions about saved work.

These reads deliberately do not load a saved record into either editor. Current
draft inspection remains separate so saved settings cannot masquerade as edits.
"""

import base64
import binascii
import hashlib
import json
import re

from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, tuple_

from src.lib.agent_studio.execution_revision_service import (
    get_execution_revision, list_execution_revisions,
)
from src.lib.agent_studio.execution_revision_service import get_execution_profile_revision
from src.lib.batch.result_files import canonical_result_files
from src.lib.chat_transcript import FLOW_SUMMARY_MESSAGE_TYPE
from src.lib.curation_workspace.removed_file_gate import RESULT_QUOTES_REMOVED_FILE
from src.lib.flows.unavailable_steps import stored_flow_step_reason_codes
from src.lib.openai_agents.config import (
    get_agent_studio_flow_run_failure_reason_max_chars,
    get_agent_studio_flow_run_lookup_max_records,
    get_agent_studio_recent_flow_run_window_days,
    get_tool_page_default_limit,
    get_tool_page_max_limit,
)
from src.models.sql.batch import Batch, BatchDocument
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.chat_message import ChatMessage
from src.models.sql.chat_session import ChatSession
from src.models.sql.pdf_document import PDFDocument
from src.models.sql.user import User


class SavedResourceInspection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "list_flows", "flow", "agent_revisions", "agent_revision",
        "flow_run_traces", "recent_flow_runs", "recent_batches", "batch",
    ]
    flow_id: str | None = None
    flow_run_id: str | None = None
    batch_id: str | None = None
    agent_id: str | None = None
    revision_id: str | None = None
    query: str | None = None
    cursor: str | None = None
    offset: int = Field(default=0, ge=0)
    before_revision: int | None = Field(default=None, ge=1)
    section: Literal["all", "instructions", "prompt_manifest", "tools", "group_prompts", "output_profile", "settings"] = "all"
    group_id: str | None = None
    start: int = Field(default=0, ge=0)
    max_chars: int | None = Field(default=None, ge=1)
    content_hash: str | None = None


class _RecentBatchesCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["recent_batches"] = "recent_batches"
    owner: int
    last_created_at: AwareDatetime
    last_id: UUID

    def encode(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode("utf-8")).decode("ascii")


def _decode_recent_batches_cursor(value: str, *, owner: int) -> _RecentBatchesCursor:
    try:
        cursor = _RecentBatchesCursor.model_validate_json(
            base64.b64decode(value, altchars=b"-_", validate=True)
        )
        if cursor.owner != owner:
            raise ValueError("Invalid batch cursor for this query")
        return cursor
    except (ValidationError, ValueError, binascii.Error) as exc:
        raise ValueError("Invalid batch cursor for this query") from exc


def _id(value: str | None, name: str) -> UUID:
    if not value:
        raise ValueError(f"Choose the {name} from the authorized catalog or saved work first")
    return UUID(value.removeprefix("ca_") if name == "agent" else value)


def _flow_summary(row):
    return {"flow_id": str(row.id), "name": row.name, "description": row.description,
            "updated_at": row.updated_at.isoformat(), "execution_count": row.execution_count}


_LIST_ACTIONS = {
    "list_flows", "agent_revisions", "flow_run_traces",
    "recent_flow_runs", "recent_batches", "batch",
}

_FILES_READ_FIELDS = (
    "file_id",
    "file_name",
    "role",
    "converted_artifact_id",
    "converted_artifact_sha256",
    "removed",
)
_QUOTED_PATH_RE = re.compile(
    r"""(?P<quote>['"])(?:[A-Za-z]:[\\/][^'"\r\n]+|\\\\[^'"\r\n\\]+\\[^'"\r\n]+|/[A-Za-z0-9._@+-][^'"\r\n]*)(?P=quote)"""
)
_WINDOWS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z]:[\\/]|\\\\[A-Za-z0-9._-]+\\)[^\s'\"\)\],;]+"
)
_POSIX_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s'\"(\[=]))/(?:(?:\.[A-Za-z0-9._@+-]+)|(?:[A-Za-z0-9._@+-]+/)+[A-Za-z0-9._@+-]*)"
)


def _sanitize_error_message(message: str) -> str:
    redacted = _QUOTED_PATH_RE.sub(
        lambda m: f"{m.group('quote')}[redacted path]{m.group('quote')}",
        message,
    )
    redacted = _WINDOWS_PATH_RE.sub("[redacted path]", redacted)
    return _POSIX_PATH_RE.sub("[redacted path]", redacted)


def _batch_page_limit() -> int:
    return min(get_tool_page_default_limit(), get_tool_page_max_limit())


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _enum_value(value) -> str | None:
    if value is None:
        return None
    return value.value if hasattr(value, "value") else str(value)


def _owned_batch_summary_query(user_id: int):
    return (
        select(
            Batch.id,
            Batch.flow_id,
            CurationFlow.name.label("flow_name"),
            Batch.status,
            Batch.total_documents,
            Batch.completed_documents,
            Batch.failed_documents,
            Batch.skipped_documents,
            Batch.review_pending_documents,
            Batch.review_exhausted_documents,
            Batch.interrupted_documents,
            Batch.send_to_curation,
            Batch.created_at,
            Batch.started_at,
            Batch.completed_at,
        )
        .outerjoin(
            CurationFlow,
            (CurationFlow.id == Batch.flow_id) & (CurationFlow.user_id == user_id),
        )
        .where(Batch.user_id == user_id)
    )


def _batch_summary(row) -> dict:
    return {
        "batch_id": str(row.id),
        "flow_id": str(row.flow_id),
        "flow_name": row.flow_name if isinstance(row.flow_name, str) else None,
        "status": _enum_value(row.status),
        "total_documents": row.total_documents,
        "completed_documents": row.completed_documents,
        "failed_documents": row.failed_documents,
        "skipped_documents": row.skipped_documents,
        "review_pending_documents": row.review_pending_documents,
        "review_exhausted_documents": row.review_exhausted_documents,
        "interrupted_documents": row.interrupted_documents,
        "send_to_curation": bool(row.send_to_curation),
        "created_at": _iso(row.created_at),
        "started_at": _iso(row.started_at),
        "completed_at": _iso(row.completed_at),
    }


def _batch_result_file_summaries(row) -> list[dict]:
    try:
        manifest = canonical_result_files(row)
    except ValueError as exc:
        raise RuntimeError("Stored batch result manifest is malformed") from exc
    summaries = []
    for item in manifest:
        summary: dict = {}
        for key in ("file_id", "filename", "format", "formatter_label", "source_label"):
            value = item.get(key)
            if isinstance(value, str) and value:
                summary[key] = value
        raw_source_labels = item.get("source_labels")
        if isinstance(raw_source_labels, list):
            source_labels = [
                label for label in raw_source_labels
                if isinstance(label, str) and label
            ]
            if source_labels:
                summary["source_labels"] = source_labels
        if summary:
            summaries.append(summary)
    return summaries


_CURATION_HANDOFF_STATUSES = frozenset({"pending", "skipped", "failed"})
_CURATION_HANDOFF_ERROR_CODES = frozenset({
    RESULT_QUOTES_REMOVED_FILE,
    "missing_review_session",
    "handoff_validation_failed",
    "handoff_failed",
})


def _sanitize_curation_handoff(review_details, *, max_chars: int) -> dict | None:
    if not isinstance(review_details, dict):
        return None
    raw = review_details.get("curation_handoff")
    if not isinstance(raw, dict):
        return None
    handoff: dict[str, str] = {}
    raw_status = raw.get("status")
    if isinstance(raw_status, str) and (status := raw_status.strip()) in _CURATION_HANDOFF_STATUSES:
        handoff["status"] = status
    raw_reason = raw.get("reason")
    if isinstance(raw_reason, str) and (reason := raw_reason.strip()):
        reason = _sanitize_error_message(reason)
        if len(reason) > max_chars:
            reason = reason[:max_chars] + "... [truncated]"
        handoff["reason"] = reason
    raw_error_code = raw.get("error_code")
    if isinstance(raw_error_code, str) and (error_code := raw_error_code.strip()) in _CURATION_HANDOFF_ERROR_CODES:
        handoff["error_code"] = error_code
    return handoff or None


def _batch_document_record(row) -> dict:
    error_message = row.error_message
    max_chars = get_agent_studio_flow_run_failure_reason_max_chars()
    if isinstance(error_message, str):
        error_message = _sanitize_error_message(error_message)
        if len(error_message) > max_chars:
            error_message = error_message[:max_chars] + "... [truncated]"
    else:
        error_message = None

    raw_selected_ids = row.selected_file_ids
    selected_file_ids = (
        [str(file_id) for file_id in raw_selected_ids]
        if isinstance(raw_selected_ids, list)
        else None
    )
    raw_selected_names = row.selected_file_names
    selected_file_names = (
        {str(k): str(v) for k, v in raw_selected_names.items() if v is not None}
        if isinstance(raw_selected_names, dict)
        else None
    )
    raw_files_read = row.files_read
    files_read = (
        [
            {key: item[key] for key in _FILES_READ_FIELDS if key in item}
            for item in raw_files_read
            if isinstance(item, dict)
        ]
        if isinstance(raw_files_read, list)
        else None
    )
    raw_review_session_ids = row.review_session_ids
    review_session_ids = (
        [str(sid) for sid in raw_review_session_ids]
        if isinstance(raw_review_session_ids, list)
        else None
    )
    return {
        "batch_document_id": str(row.id),
        "position": row.position,
        "document_id": str(row.document_id),
        "document_title": row.document_title if isinstance(row.document_title, str) else None,
        "document_filename": row.document_filename if isinstance(row.document_filename, str) else None,
        "status": _enum_value(row.status),
        "selected_file_ids": selected_file_ids,
        "selected_file_names": selected_file_names,
        "files_read": files_read,
        "skip_reason": row.skip_reason if isinstance(row.skip_reason, str) else None,
        "error_message": error_message,
        "output_status": row.output_status if isinstance(row.output_status, str) else None,
        "result_files": _batch_result_file_summaries(row),
        "review_session_ids": review_session_ids,
        "curation_handoff": _sanitize_curation_handoff(
            row.review_details, max_chars=max_chars
        ),
        "processing_time_ms": row.processing_time_ms,
        "processed_at": _iso(row.processed_at),
    }


def _owned_flow_run_summaries(user_id: int, *conditions):
    """Select the caller's own flow_summary rows from non-deleted sessions, newest first."""
    return (
        select(ChatMessage.created_at, ChatMessage.payload_json,
               ChatMessage.trace_id, ChatMessage.session_id)
        .join(ChatSession, ChatSession.session_id == ChatMessage.session_id)
        .join(User, User.auth_sub == ChatSession.user_auth_sub)
        .where(User.id == user_id, ChatSession.deleted_at.is_(None),
               ChatMessage.chat_kind == ChatSession.chat_kind,
               ChatMessage.message_type == FLOW_SUMMARY_MESSAGE_TYPE, *conditions)
        .order_by(ChatMessage.created_at.desc(), ChatMessage.message_id.desc())
    )


def _flow_run_record(row) -> dict:
    """Project a stored flow summary to safe fields; never raw reasons or replay events."""
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    document_id = str(payload.get("document_id") or "").strip() or None
    trace_id = str(payload.get("trace_id") or row.trace_id or "").strip() or None
    failure_reason = payload.get("failure_reason")
    max_chars = get_agent_studio_flow_run_failure_reason_max_chars()
    if isinstance(failure_reason, str) and len(failure_reason) > max_chars:
        failure_reason = failure_reason[:max_chars] + "... [truncated]"
    elif not isinstance(failure_reason, str):
        failure_reason = None
    return {
        "flow_run_id": str(payload.get("flow_run_id") or "").strip() or None,
        "flow_name": payload.get("flow_name") if isinstance(payload.get("flow_name"), str) else None,
        "created_at": row.created_at.isoformat(),
        "status": payload.get("status") if payload.get("status") in {"completed", "failed"} else None,
        "session_id": row.session_id,
        "document_loaded": document_id is not None,
        "document_id": document_id,
        "trace_id": trace_id,
        "failure_reason": failure_reason,
        # None: the record predates stored reason codes; use failure_reason only.
        "reason_codes": stored_flow_step_reason_codes(payload.get("unavailable_step_reason_codes")),
    }


def _fit_run_page(build, records: list[dict], *, has_more: bool, offset: int, next_arguments: dict):
    """Return the complete requested ordered page and its row continuation."""
    return build(records, complete=not has_more, next_call={
        "tool": "inspect_saved_studio_resource",
        "arguments": {**next_arguments, "offset": offset + len(records)},
    } if has_more else None)


def _read_saved_resource(db, *, user_id: int, active_group_ids: list[str], request: SavedResourceInspection):
    """No writes or arbitrary SQL; all selectors are constrained to the caller."""
    if user_id is None:
        raise ValueError("Authenticated saved-work access is unavailable")
    if request.cursor is not None and request.action != "recent_batches":
        raise ValueError("cursor is only supported for recent_batches")
    if request.action == "recent_batches":
        if request.offset:
            raise ValueError("Use cursor from next_call to paginate recent_batches")
        limit = _batch_page_limit()
        statement = _owned_batch_summary_query(user_id)
        if request.cursor is not None:
            token = _decode_recent_batches_cursor(request.cursor, owner=user_id)
            statement = statement.where(
                tuple_(Batch.created_at, Batch.id) < (token.last_created_at, token.last_id)
            )
        rows = db.execute(
            statement
            .order_by(Batch.created_at.desc(), Batch.id.desc())
            .limit(limit + 1)
        ).all()
        page_rows = rows[:limit]
        has_more = len(rows) > limit
        next_call = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = _RecentBatchesCursor(
                owner=user_id,
                last_created_at=last.created_at,
                last_id=last.id,
            ).encode()
            next_call = {
                "tool": "inspect_saved_studio_resource",
                "arguments": {"action": "recent_batches", "cursor": next_cursor},
            }
        return {
            "saved": True,
            "loaded_in_editor": False,
            "source": "owned_saved_batches",
            "batches": [_batch_summary(row) for row in page_rows],
            "complete": not has_more,
            "next_call": next_call,
        }
    if request.action == "batch":
        batch_id = _id(request.batch_id, "batch")
        batch_row = db.execute(
            _owned_batch_summary_query(user_id).where(Batch.id == batch_id)
        ).one_or_none()
        if batch_row is None:
            raise ValueError("This saved batch is unavailable to you")
        limit = _batch_page_limit()
        doc_rows = db.execute(
            select(
                BatchDocument.id,
                BatchDocument.position,
                BatchDocument.document_id,
                PDFDocument.title.label("document_title"),
                PDFDocument.filename.label("document_filename"),
                BatchDocument.status,
                BatchDocument.selected_file_ids,
                BatchDocument.selected_file_names,
                BatchDocument.files_read,
                BatchDocument.skip_reason,
                BatchDocument.error_message,
                BatchDocument.output_status,
                BatchDocument.result_files,
                BatchDocument.review_session_ids,
                BatchDocument.review_details,
                BatchDocument.processing_time_ms,
                BatchDocument.processed_at,
            )
            .outerjoin(
                PDFDocument,
                (PDFDocument.id == BatchDocument.document_id)
                & (PDFDocument.user_id == user_id),
            )
            .where(BatchDocument.batch_id == batch_id)
            .order_by(BatchDocument.position.asc(), BatchDocument.id.asc())
            .offset(request.offset)
            .limit(limit + 1)
        ).all()
        documents = [_batch_document_record(row) for row in doc_rows[:limit]]
        return _fit_run_page(
            lambda page, **paging: {
                "saved": True,
                "loaded_in_editor": False,
                "source": "owned_saved_batches",
                **_batch_summary(batch_row),
                "documents": page,
                **paging,
            },
            documents,
            has_more=len(doc_rows) > limit,
            offset=request.offset,
            next_arguments={"action": "batch", "batch_id": str(batch_id)},
        )
    if request.action == "recent_flow_runs":
        if not request.flow_id:
            raise ValueError("Open a saved flow or pass its flow_id to list its recent runs")
        flow_id = _id(request.flow_id, "flow")
        flow = db.scalars(select(CurationFlow).where(
            CurationFlow.user_id == user_id, CurationFlow.is_active.is_(True),
            CurationFlow.id == flow_id,
        )).one_or_none()
        if flow is None:
            raise ValueError("This saved flow is unavailable to you")
        limit = get_tool_page_default_limit()
        window_days = get_agent_studio_recent_flow_run_window_days()
        since = datetime.now(timezone.utc) - timedelta(days=window_days)
        rows = db.execute(
            _owned_flow_run_summaries(
                user_id,
                ChatMessage.created_at >= since,
                ChatMessage.payload_json["flow_id"].astext == str(flow_id),
            ).offset(request.offset).limit(limit + 1)
        ).all()
        records = [_flow_run_record(row) for row in rows[:limit]]
        return _fit_run_page(
            lambda page, **paging: {
                "saved": True, "loaded_in_editor": False, "flow_id": str(flow_id),
                "flow_name": flow.name, "source": "owned_saved_chat_run_records",
                "window_days": window_days, "runs": page, **paging,
            },
            records, has_more=len(rows) > limit, offset=request.offset,
            next_arguments={"action": "recent_flow_runs", "flow_id": str(flow_id)},
        )
    if request.action == "flow_run_traces":
        run_id = str(_id(request.flow_run_id, "flow run"))
        limit = get_tool_page_default_limit()
        statement = (
            select(ChatMessage.trace_id).distinct()
            .join(ChatSession, ChatSession.session_id == ChatMessage.session_id)
            .join(User, User.auth_sub == ChatSession.user_auth_sub)
            .where(User.id == user_id, ChatSession.deleted_at.is_(None),
                   ChatMessage.chat_kind == ChatSession.chat_kind,
                   ChatMessage.payload_json["flow_run_id"].astext == run_id,
                   ChatMessage.trace_id.is_not(None), ChatMessage.trace_id != "")
            .order_by(ChatMessage.trace_id).offset(request.offset).limit(limit + 1)
        )
        # A run refused before start has no trace; return its stored terminal
        # record so the lookup never looks empty for a real, owned run.
        run_records = [_flow_run_record(row) for row in db.execute(
            _owned_flow_run_summaries(
                user_id, ChatMessage.payload_json["flow_run_id"].astext == run_id,
            ).limit(get_agent_studio_flow_run_lookup_max_records())
        ).all()]
        rows = db.scalars(statement).all()
        return {"saved": True, "loaded_in_editor": False, "flow_run_id": run_id,
                "source": "owned_saved_chat_run_records", "runs": run_records,
                "trace_ids": rows[:limit], "complete": len(rows) <= limit,
                "next_call": {"tool": "inspect_saved_studio_resource", "arguments": {
                    "action": "flow_run_traces", "flow_run_id": run_id,
                    "offset": request.offset + limit,
                }} if len(rows) > limit else None}

    if request.action in {"list_flows", "flow"}:
        statement = select(CurationFlow).where(
            CurationFlow.user_id == user_id, CurationFlow.is_active.is_(True),
        )
        if request.action == "flow":
            row = db.scalars(statement.where(CurationFlow.id == _id(request.flow_id, "flow"))).one_or_none()
            if row is None:
                raise ValueError("This saved flow is unavailable to you")
            return {"saved": True, "loaded_in_editor": False,
                    **_flow_summary(row), "flow_definition": row.flow_definition}
        if request.query:
            statement = statement.where(CurationFlow.name.icontains(request.query, autoescape=True))
        limit = get_tool_page_default_limit()
        rows = db.scalars(statement.order_by(CurationFlow.updated_at.desc(), CurationFlow.id)
                          .offset(request.offset).limit(limit + 1)).all()
        return {"saved": True, "flows": [_flow_summary(row) for row in rows[:limit]],
                "next_call": {"tool": "inspect_saved_studio_resource", "arguments": {
                    "action": "list_flows", "query": request.query, "offset": request.offset + limit,
                }} if len(rows) > limit else None}

    agent_id = _id(request.agent_id, "agent")
    if request.action == "agent_revisions":
        rows, cursor = list_execution_revisions(
            db, agent_id, user_id, active_group_ids=active_group_ids,
            before_revision=request.before_revision,
        )
        return {"saved": True, "agent_id": str(agent_id), "revisions": [{
            "revision_id": str(row.id), "revision": row.revision,
            "fingerprint": row.fingerprint, "notes": row.notes,
            "created_at": row.created_at.isoformat(),
        } for row, _ in rows], "next_call": {
            "tool": "inspect_saved_studio_resource", "arguments": {
                "action": "agent_revisions", "agent_id": request.agent_id, "before_revision": cursor,
            },
        } if cursor is not None else None}

    row, saved = get_execution_revision(
        db, agent_id, _id(request.revision_id, "revision"), user_id,
        active_group_ids=active_group_ids,
    )
    output_profile = None
    pin = saved.output_contract.generic_profile_ref
    if pin is not None:
        # get_execution_revision has already verified this exact profile pin and
        # the caller's access. Use the same authorized read for its field details.
        profile = get_execution_profile_revision(
            db, agent_id, row.id, user_id, active_group_ids=active_group_ids,
        )
        output_profile = {"profile_id": str(pin.profile_id), "revision_id": str(profile.id),
                          "revision": profile.revision, "fingerprint": profile.fingerprint,
                          "contract": profile.contract}
    return {"saved": True, "loaded_in_editor": False, "agent_id": str(agent_id),
            "revision_id": str(row.id), "revision": row.revision, "fingerprint": row.fingerprint,
            "snapshot": saved.model_dump(mode="json"), "output_profile": output_profile}


def _serialized(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _bounded_saved_record(record: dict, request: SavedResourceInspection) -> dict:
    """Return the authorized selected section or exact requested detail view."""
    if request.group_id is not None and request.section != "group_prompts":
        raise ValueError("Choose group_prompts before selecting a group")
    selected = record
    if request.section != "all":
        if request.action != "agent_revision":
            raise ValueError("Sections are available for an exact saved agent revision")
        snapshot = record["snapshot"]
        if request.section == "instructions":
            selected = snapshot["instructions"]
        elif request.section == "prompt_manifest":
            selected = snapshot["prompt_layer_manifest"]
        elif request.section == "output_profile":
            selected = record["output_profile"]
        elif request.section == "tools":
            selected = {key: snapshot.get(key) for key in (
                "tool_ids", "system_managed_tool_ids", "group_tool_policy",
            )}
        elif request.section == "group_prompts":
            layers = snapshot.get("group_prompt_layers", {})
            overrides = snapshot.get("group_prompt_overrides", {})
            if request.group_id is not None:
                if request.group_id not in layers and request.group_id not in overrides:
                    raise ValueError("This group has no prompt layer in the saved revision")
                layers = {request.group_id: layers.get(request.group_id)}
                overrides = {request.group_id: overrides.get(request.group_id)}
            selected = {"group_prompt_layers": layers, "group_prompt_overrides": overrides,
                        "group_rules_enabled": snapshot.get("group_rules_enabled")}
        else:
            selected = {key: value for key, value in snapshot.items() if key not in {
                "instructions", "group_prompt_layers", "group_prompt_overrides",
                "prompt_layer_manifest", "tool_ids", "system_managed_tool_ids", "group_tool_policy",
            }}

    serialized = _serialized(selected)
    identity = "sha256:" + hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    if request.start > len(serialized):
        raise ValueError("start exceeds the saved record section length")
    if (request.start or request.content_hash is not None) and request.content_hash != identity:
        raise ValueError("Saved content changed or its identity is missing; restart this section")
    requested = request.max_chars if request.max_chars is not None else len(serialized)
    common = {"saved": True, "loaded_in_editor": False, "section": request.section,
              "content_hash": identity, "total_chars": len(serialized)}

    inline = {**(record if request.section == "all" else {"detail": selected}),
              **common, "complete": True, "next_call": None}
    if request.start == 0 and len(serialized) <= requested:
        return inline

    def page(end):
        complete = end == len(serialized)
        args = request.model_dump(exclude_none=True)
        args.update(start=end, max_chars=requested, content_hash=identity)
        return {**common, "encoding": "json", "start": request.start, "end": end,
                "content": serialized[request.start:end], "complete": complete,
                "next_call": None if complete else {
                    "tool": "inspect_saved_studio_resource", "arguments": args,
                }}

    return page(min(request.start + requested, len(serialized)))


def inspect_saved_resource(db, *, user_id: int, active_group_ids: list[str], request: SavedResourceInspection):
    # Reauthorize on every page; hashes are continuity checks, never access grants.
    record = _read_saved_resource(db, user_id=user_id, active_group_ids=active_group_ids, request=request)
    if request.action in _LIST_ACTIONS:
        if request.section != "all" or request.start or request.content_hash or request.group_id:
            raise ValueError("Use the list's next_call to continue saved record listings")
        return record
    return _bounded_saved_record(record, request)
