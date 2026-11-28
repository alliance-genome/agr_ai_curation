"""Scrub historical provider conversion per-file details and failed messages (ALL-1343).

Provider conversion endpoints are reference-wide and can include file names,
classes, file counts, readiness hints, and error text for files belonging to
other groups. Prior to ALL-1343:
- ``pdf_processing_jobs.metadata_json["document_source"]`` persisted
  ``per_file_progress``, ``converted_classes``, and ``conversion_error_message``.
- Failed provider-conversion jobs persisted raw provider failure text in
  ``pdf_processing_jobs.message`` / ``error_message`` (which SQL failure sync
  and stale reconciliation also copied onto ``pdf_documents.error_message`` and
  ``pdf_document_files.error_message``).
- Running or interrupted provider-conversion jobs could persist ``35%`` and a
  main-text-ready message from another group's conversion before any authorized
  artifact was selected for the paper, and retain ``35%`` after timing out,
  being cancelled, or receiving a final ``failed``, ``no_sources``, ``converted``,
  or ``unknown`` provider response whose follow-up failed before updating
  ``progress_percentage``.
- Older running jobs (before commit ``cc0ce06dd``) persisted reference-wide
  pending file counts in ``message`` (e.g. ``"... conversion running (2 files pending)"``).

This forward-only migration:
1. Strips disallowed keys from ``pdf_processing_jobs.metadata_json["document_source"]``,
   keeping only the allowlisted aggregate keys.
2. Reconstructs historical raw provider failure strings from each affected row's
   ``conversion_error_message`` and failed ``per_file_progress`` entries using
   the historical formatter's truthiness rules (including whitespace-only errors),
   and normalizes both detail-bearing and aggregate provider failure / no-sources
   wording (including truncated raw copies down to 1 character) on
   ``pdf_processing_jobs.message``, ``pdf_processing_jobs.error_message``,
   ``pdf_documents.error_message``, and ``pdf_document_files.error_message`` to
   one canonical wording per ``(conversion_status, conversion_job_id)``.
   Completed jobs and independent errors (such as stale-inactivity, timeout,
   cancellation, or artifact-listing failures) are preserved.
3. Independently normalizes legacy progress and aggregate status messages when no
   authorized main ``source_provider_converted_artifact_id`` is recorded on
   ``pdf_document_files`` so clean and detail-bearing historical rows converge:
   - ``progress_percentage == 35`` -> ``20`` when ``conversion_status`` is in
     ``{"running", "failed", "no_sources", "unknown"}`` and
     ``status != "completed"``.
   - ``progress_percentage < 35`` -> ``35`` when ``conversion_status == "converted"``
     and ``status != "completed"`` (converging interrupted ``converted`` waits
     whose listing failed after a 20% vs 35% prior poll while preserving
     legitimate aggregate ``converted`` progress at ``35%`` and recorded main
     selections).
   - Main-text-ready, legacy pending-count, and provider-labeled aggregate
     status messages -> one canonical wording for ``conversion_status``
     (``"Provider conversion running"``,
     ``"Provider conversion completed; locating converted Markdown"``,
     ``"Waiting for provider conversion status"``, etc.), preserving independent
     terminal reasons and recorded main selections.

Revision ID: e1343a1b2c3d
Revises: c1460f9a0b1d
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from src.lib.packages.document_source_provider_loader import (
    load_document_source_provider_catalog,
)
from src.schemas.pdf_jobs import (
    ALLOWED_DOCUMENT_SOURCE_METADATA_KEYS,
    sanitize_pdf_job_metadata,
)


revision: str = "e1343a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "c1460f9a0b1d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_READY_PROGRESS_MESSAGE_SUFFIX = "main text is ready; importing converted markdown"
_AGGREGATE_SELECTED_MAIN_READY_MESSAGE = (
    "Provider main text is ready; importing converted Markdown"
)
_AGGREGATE_RUNNING_MESSAGE = "Provider conversion running"
_AGGREGATE_CONVERTED_MESSAGE = "Provider conversion completed; locating converted Markdown"
_AGGREGATE_NO_SOURCES_MESSAGE = "Provider conversion found no convertible source files"
_AGGREGATE_UNKNOWN_MESSAGE = "Waiting for provider conversion status"
_NON_CONVERTED_STATUSES_FOR_35_RESET = frozenset(
    {"running", "failed", "no_sources", "unknown"}
)
_RUNNING_MESSAGE_RE = re.compile(
    r"^.+ conversion running(?: \(\d+ files? pending\))?$",
    re.IGNORECASE,
)
_CONVERTED_MESSAGE_RE = re.compile(
    r"^.+ conversion completed; locating converted markdown$",
    re.IGNORECASE,
)
_PROVIDER_FAILURE_MESSAGE_RE = re.compile(
    r"^.+ conversion failed(?: \(job [^)]+\))?$",
    re.IGNORECASE,
)
_NO_SOURCES_MESSAGE_RE = re.compile(
    r"^.+ (?:conversion )?found no convertible source files$",
    re.IGNORECASE,
)
_UNKNOWN_MESSAGE_RE = re.compile(
    r"^waiting for .+ conversion status$",
    re.IGNORECASE,
)


def _decode_json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return None


def _registered_provider_labels() -> tuple[str, ...]:
    """Return core and package-registered provider display labels without hardcoding any instance."""
    labels: list[str] = ["Provider"]
    for loaded in load_document_source_provider_catalog().registrations:
        display_label = str(loaded.registration.presentation.display_label or "").strip()
        if display_label and display_label not in labels:
            labels.append(display_label)
    return tuple(labels)


def _aggregate_failure_message(conversion_job_id: Any) -> str:
    job_id = str(conversion_job_id).strip() if conversion_job_id is not None else ""
    if job_id:
        return f"Provider conversion failed (job {job_id})"
    return "Provider conversion failed"


def _aggregate_message_for_status(conversion_status: str, conversion_job_id: Any) -> str:
    if conversion_status == "converted":
        return _AGGREGATE_CONVERTED_MESSAGE
    if conversion_status == "failed":
        return _aggregate_failure_message(conversion_job_id)
    if conversion_status == "no_sources":
        return _AGGREGATE_NO_SOURCES_MESSAGE
    if conversion_status == "unknown":
        return _AGGREGATE_UNKNOWN_MESSAGE
    return _AGGREGATE_RUNNING_MESSAGE


def _is_recognized_progress_message(text: str) -> bool:
    stripped = text.strip()
    return (
        stripped.lower().endswith(_READY_PROGRESS_MESSAGE_SUFFIX)
        or bool(_RUNNING_MESSAGE_RE.match(stripped))
        or bool(_CONVERTED_MESSAGE_RE.match(stripped))
        or bool(_UNKNOWN_MESSAGE_RE.match(stripped))
    )


def _is_recognized_provider_error(
    candidate: str,
    *,
    provider_error_texts: set[str],
    aggregate_failure_prefix_texts: set[str],
    no_sources_prefix_texts: set[str],
    conversion_status: str,
) -> bool:
    if provider_error_texts and _matches_provider_error(candidate, provider_error_texts):
        return True
    stripped = candidate.strip()
    if aggregate_failure_prefix_texts and _matches_provider_error(
        candidate, aggregate_failure_prefix_texts
    ):
        return True
    if conversion_status == "failed" and _PROVIDER_FAILURE_MESSAGE_RE.match(stripped):
        return True
    if no_sources_prefix_texts and _matches_provider_error(
        candidate, no_sources_prefix_texts
    ):
        return True
    if conversion_status == "no_sources" and _NO_SOURCES_MESSAGE_RE.match(stripped):
        return True
    return False


def _normalized_provider_error_text(
    candidate: str | None,
    *,
    provider_error_texts: set[str],
    aggregate_failure_prefix_texts: set[str],
    no_sources_prefix_texts: set[str],
    independent_full_errors: set[str],
    conversion_status: str,
    failure_replacement: str,
) -> str | None:
    """Return canonical aggregate wording when candidate is a provider failure/no_sources message."""
    if not isinstance(candidate, str) or not candidate:
        return None
    # Priority 1: reconstructed raw provider errors always scrub, even if a
    # truncated restricted filename happens to share a prefix with an
    # independent job message (e.g. a filename starting with 'Job ma' vs stale
    # 'Job marked failed...'), using the canonical wording for the stored status.
    if provider_error_texts and _matches_provider_error(candidate, provider_error_texts):
        return (
            _AGGREGATE_NO_SOURCES_MESSAGE
            if conversion_status == "no_sources"
            else failure_replacement
        )
    # Priority 2: preserve prefixes of an unmatched independent error recorded
    # on an associated job, paper, or main-file row (e.g. 'Provid' when the
    # paper holds 'Provider conversion requires a request curator token').
    if independent_full_errors and any(
        full.startswith(candidate) for full in independent_full_errors
    ):
        return None
    # Priority 3: normalize canonical aggregate failure / no_sources wording
    # and its truncated prefixes.
    stripped = candidate.strip()
    if aggregate_failure_prefix_texts and _matches_provider_error(
        candidate, aggregate_failure_prefix_texts
    ):
        return failure_replacement
    if conversion_status == "failed" and _PROVIDER_FAILURE_MESSAGE_RE.match(stripped):
        return failure_replacement
    if no_sources_prefix_texts and _matches_provider_error(
        candidate, no_sources_prefix_texts
    ):
        return _AGGREGATE_NO_SOURCES_MESSAGE
    if conversion_status == "no_sources" and _NO_SOURCES_MESSAGE_RE.match(stripped):
        return _AGGREGATE_NO_SOURCES_MESSAGE
    return None


def _reconstruct_provider_error_texts(doc_source: Mapping[str, Any]) -> set[str]:
    """Reconstruct raw provider failure strings matching the historical formatter's truthiness."""
    texts: set[str] = set()
    raw_error = doc_source.get("conversion_error_message")
    if isinstance(raw_error, str) and raw_error:
        texts.add(raw_error)
        stripped = raw_error.strip()
        if stripped:
            texts.add(stripped)

    raw_progress = doc_source.get("per_file_progress")
    if isinstance(raw_progress, list):
        named_failures: list[str] = []
        raw_failures: list[str] = []
        for entry in raw_progress:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("status") or "").strip().lower() != "failed":
                continue
            error = entry.get("error")
            if not error:
                continue
            source = entry.get("source")
            source_name = (
                source.get("display_name")
                if isinstance(source, Mapping)
                else None
            )
            error_text = str(error)
            if source_name:
                named = f"{source_name}: {error}"
                named_failures.append(named)
                texts.add(named)
            else:
                named_failures.append(error_text)
            raw_failures.append(error_text)
            texts.add(error_text)
        if named_failures:
            texts.add("; ".join(named_failures))
        if raw_failures:
            texts.add("; ".join(raw_failures))
    return texts


def _matches_provider_error(candidate: str | None, provider_error_texts: set[str]) -> bool:
    """Match an exact or truncated (1..N chars) copy of a reconstructed provider error."""
    if not isinstance(candidate, str) or not candidate:
        return False
    return any(raw.startswith(candidate) for raw in provider_error_texts)


def _has_selected_converted_main_artifact(
    connection: sa.Connection,
    document_id: Any,
) -> bool:
    """Return whether the paper's main file records a selected converted artifact."""
    main_row = connection.execute(
        sa.text(
            "SELECT source_provider_converted_artifact_id "
            "FROM pdf_document_files "
            "WHERE document_id = :doc_id AND role = 'main'"
        ),
        {"doc_id": document_id},
    ).mappings().first()
    if main_row is None:
        return False
    artifact_id = main_row["source_provider_converted_artifact_id"]
    return isinstance(artifact_id, str) and bool(artifact_id.strip())


def scrub_provider_conversion_job_details(connection: sa.Connection) -> dict[str, int]:
    """Scrub legacy per-file conversion metadata, copied failure text, and readiness/count leaks."""
    is_postgres = connection.dialect.name == "postgresql"
    where_clause = (
        "metadata_json ? 'document_source'"
        if is_postgres
        else "metadata_json IS NOT NULL"
    )
    rows = connection.execute(
        sa.text(
            "SELECT id, document_id, status, current_stage, progress_percentage, "
            "message, error_message, metadata_json "
            f"FROM pdf_processing_jobs WHERE {where_clause}"
        )
    ).mappings().all()

    metadata_param = (
        sa.bindparam("metadata_json", type_=postgresql.JSONB())
        if is_postgres
        else sa.bindparam("metadata_json")
    )
    update_job_stmt = sa.text(
        "UPDATE pdf_processing_jobs "
        "SET metadata_json = :metadata_json, "
        "progress_percentage = :progress_percentage, "
        "message = :message, "
        "error_message = :error_message "
        "WHERE id = :id"
    ).bindparams(metadata_param)

    provider_labels = _registered_provider_labels()
    counts = {"jobs_updated": 0, "documents_updated": 0, "files_updated": 0}

    for row in rows:
        metadata = _decode_json_object(row["metadata_json"])
        if metadata is None:
            continue
        doc_source = metadata.get("document_source")
        if not isinstance(doc_source, Mapping):
            continue

        has_disallowed_keys = any(
            str(key) not in ALLOWED_DOCUMENT_SOURCE_METADATA_KEYS
            for key in doc_source
        )

        sanitized_metadata = (
            sanitize_pdf_job_metadata(metadata) if has_disallowed_keys else metadata
        )
        new_progress = row["progress_percentage"]
        new_message = row["message"]
        new_error_message = row["error_message"]

        provider_error_texts = (
            _reconstruct_provider_error_texts(doc_source) if has_disallowed_keys else set()
        )
        conversion_status = str(doc_source.get("conversion_status") or "").strip().lower()
        conversion_job_id = doc_source.get("conversion_job_id")
        conversion_job_id_text = (
            str(conversion_job_id).strip() if conversion_job_id is not None else ""
        )
        failure_replacement = _aggregate_failure_message(conversion_job_id)

        # Include canonical aggregate failure / no_sources strings for every
        # registered provider label plus any recognized wording still stored on
        # the job so truncated copies on job, paper, or file rows converge even
        # when the job itself was truncated or replaced by stale reconciliation.
        aggregate_failure_prefix_texts: set[str] = set()
        no_sources_prefix_texts: set[str] = set()
        if conversion_status == "failed":
            for label in provider_labels:
                aggregate_failure_prefix_texts.add(f"{label} conversion failed")
                if conversion_job_id_text:
                    aggregate_failure_prefix_texts.add(
                        f"{label} conversion failed (job {conversion_job_id_text})"
                    )
        elif conversion_status == "no_sources":
            for label in provider_labels:
                no_sources_prefix_texts.add(
                    f"{label} found no convertible source files"
                )
                no_sources_prefix_texts.add(
                    f"{label} conversion found no convertible source files"
                )
        for raw_text in (row["message"], row["error_message"]):
            if not isinstance(raw_text, str) or not raw_text:
                continue
            stripped_text = raw_text.strip()
            if conversion_status == "failed" and _PROVIDER_FAILURE_MESSAGE_RE.match(
                stripped_text
            ):
                aggregate_failure_prefix_texts.add(raw_text)
                if stripped_text:
                    aggregate_failure_prefix_texts.add(stripped_text)
            elif conversion_status == "no_sources" and _NO_SOURCES_MESSAGE_RE.match(
                stripped_text
            ):
                no_sources_prefix_texts.add(raw_text)
                if stripped_text:
                    no_sources_prefix_texts.add(stripped_text)

        needs_error_table_check = bool(
            provider_error_texts
            or aggregate_failure_prefix_texts
            or no_sources_prefix_texts
            or conversion_status in {"failed", "no_sources"}
        )
        doc_row = (
            connection.execute(
                sa.text("SELECT id, error_message FROM pdf_documents WHERE id = :doc_id"),
                {"doc_id": row["document_id"]},
            ).mappings().first()
            if needs_error_table_check
            else None
        )
        file_rows = (
            connection.execute(
                sa.text(
                    "SELECT id, role, error_message FROM pdf_document_files "
                    "WHERE document_id = :doc_id AND error_message IS NOT NULL"
                ),
                {"doc_id": row["document_id"]},
            ).mappings().all()
            if needs_error_table_check
            else []
        )

        # Collect unmatched independent full errors across the job, paper, and
        # main-file rows so a truncated independent error (e.g. 'Provid' on the
        # job with 'Provider conversion requires a request curator token' on the
        # paper/file) is preserved instead of rewritten as a conversion failure.
        independent_candidates: list[Any] = [row["error_message"]]
        if row["status"] == "failed":
            independent_candidates.append(row["message"])
        if doc_row is not None:
            independent_candidates.append(doc_row["error_message"])
        for file_row in file_rows:
            if file_row["role"] == "main":
                independent_candidates.append(file_row["error_message"])

        independent_full_errors: set[str] = set()
        for candidate in independent_candidates:
            if not isinstance(candidate, str) or not candidate:
                continue
            if _is_recognized_progress_message(candidate):
                continue
            if _is_recognized_provider_error(
                candidate,
                provider_error_texts=provider_error_texts,
                aggregate_failure_prefix_texts=aggregate_failure_prefix_texts,
                no_sources_prefix_texts=no_sources_prefix_texts,
                conversion_status=conversion_status,
            ):
                continue
            independent_full_errors.add(candidate)

        normalized_msg_err: str | None = None
        if row["status"] != "completed":
            normalized_msg_err = _normalized_provider_error_text(
                new_message,
                provider_error_texts=provider_error_texts,
                aggregate_failure_prefix_texts=aggregate_failure_prefix_texts,
                no_sources_prefix_texts=no_sources_prefix_texts,
                independent_full_errors=independent_full_errors,
                conversion_status=conversion_status,
                failure_replacement=failure_replacement,
            )
            if normalized_msg_err is not None:
                new_message = normalized_msg_err

        normalized_err = _normalized_provider_error_text(
            new_error_message,
            provider_error_texts=provider_error_texts,
            aggregate_failure_prefix_texts=aggregate_failure_prefix_texts,
            no_sources_prefix_texts=no_sources_prefix_texts,
            independent_full_errors=independent_full_errors,
            conversion_status=conversion_status,
            failure_replacement=failure_replacement,
        )
        if normalized_err is not None:
            new_error_message = normalized_err

        needs_35_reset_check = (
            conversion_status in _NON_CONVERTED_STATUSES_FOR_35_RESET
            and row["status"] != "completed"
            and new_progress == 35
        )
        needs_converted_pct_check = (
            conversion_status == "converted"
            and row["status"] != "completed"
            and isinstance(new_progress, int)
            and new_progress < 35
        )
        is_recognized_progress_msg = (
            bool(conversion_status)
            and row["status"] != "completed"
            and isinstance(new_message, str)
            and _is_recognized_progress_message(new_message)
        )
        is_active_conversion_error_msg = (
            bool(conversion_status)
            and row["status"] in {"running", "cancel_requested"}
            and row["current_stage"] == "provider_conversion"
            and normalized_msg_err is not None
        )
        has_selected_main = (
            _has_selected_converted_main_artifact(connection, row["document_id"])
            if (
                needs_35_reset_check
                or needs_converted_pct_check
                or is_recognized_progress_msg
                or is_active_conversion_error_msg
            )
            else False
        )

        # Normalize legacy progress disclosures across non-completed waits when no
        # authorized main artifact is recorded:
        # - non-converted statuses (running, failed, no_sources, unknown): 35% -> 20%
        # - converted status whose follow-up listing failed after a 20% poll: <35% -> 35%
        # Both converge clean and detail-bearing historical rows to one percentage per
        # aggregate status while preserving legitimate converted 35% and selected mains.
        if needs_35_reset_check and not has_selected_main:
            new_progress = 20
        elif needs_converted_pct_check and not has_selected_main:
            new_progress = 35

        # Normalize all recognized conversion progress messages uniformly so
        # clean and detail-bearing historical rows converge:
        # - when an authorized main artifact is recorded: canonical selected-main
        #   ready wording (matching the current worker, including active
        #   provider_conversion waits whose provider status was failed/no_sources)
        # - otherwise: canonical wording for the stored aggregate conversion_status
        # Independent terminal errors (listing, timeout, cancel, stale) are preserved.
        if is_recognized_progress_msg or (
            has_selected_main and is_active_conversion_error_msg
        ):
            new_message = (
                _AGGREGATE_SELECTED_MAIN_READY_MESSAGE
                if has_selected_main
                else _aggregate_message_for_status(
                    conversion_status, conversion_job_id
                )
            )

        job_changed = (
            has_disallowed_keys
            or new_progress != row["progress_percentage"]
            or new_message != row["message"]
            or new_error_message != row["error_message"]
        )
        if job_changed:
            encoded_metadata: Any = (
                sanitized_metadata if is_postgres else json.dumps(sanitized_metadata)
            )
            connection.execute(
                update_job_stmt,
                {
                    "id": row["id"],
                    "metadata_json": encoded_metadata,
                    "progress_percentage": new_progress,
                    "message": new_message,
                    "error_message": new_error_message,
                },
            )
            counts["jobs_updated"] += 1

        if not needs_error_table_check:
            continue

        if doc_row is not None:
            doc_err = doc_row["error_message"]
            doc_replacement = _normalized_provider_error_text(
                doc_err,
                provider_error_texts=provider_error_texts,
                aggregate_failure_prefix_texts=aggregate_failure_prefix_texts,
                no_sources_prefix_texts=no_sources_prefix_texts,
                independent_full_errors=independent_full_errors,
                conversion_status=conversion_status,
                failure_replacement=failure_replacement,
            )
            if doc_replacement is not None and doc_replacement != doc_err:
                connection.execute(
                    sa.text(
                        "UPDATE pdf_documents SET error_message = :error_message WHERE id = :doc_id"
                    ),
                    {"doc_id": row["document_id"], "error_message": doc_replacement},
                )
                counts["documents_updated"] += 1

        for file_row in file_rows:
            file_err = file_row["error_message"]
            file_replacement = _normalized_provider_error_text(
                file_err,
                provider_error_texts=provider_error_texts,
                aggregate_failure_prefix_texts=aggregate_failure_prefix_texts,
                no_sources_prefix_texts=no_sources_prefix_texts,
                independent_full_errors=independent_full_errors,
                conversion_status=conversion_status,
                failure_replacement=failure_replacement,
            )
            if file_replacement is not None and file_replacement != file_err:
                connection.execute(
                    sa.text(
                        "UPDATE pdf_document_files SET error_message = :error_message "
                        "WHERE id = :file_id"
                    ),
                    {"file_id": file_row["id"], "error_message": file_replacement},
                )
                counts["files_updated"] += 1

    return counts


def upgrade() -> None:
    scrub_provider_conversion_job_details(op.get_bind())


def downgrade() -> None:
    raise RuntimeError(
        "Scrubbing historical provider conversion details is forward-only; "
        "stripped per-file conversion metadata and raw provider errors are not recoverable"
    )
