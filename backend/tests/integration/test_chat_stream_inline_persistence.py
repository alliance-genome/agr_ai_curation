"""Integration coverage for the chat completion path over inline-persisted rows.

This branch moved the first durable extraction write into the specialist
runtime (``run_specialist_with_events`` -> ``persist_inline_validated_extraction_result``).
The chat-stream / non-stream completion paths must therefore stop first-inserting
builder-backed extractions: when an ``INTERNAL_EXTRACTION_RESULT`` event already
carries a persisted ``extraction_result_id``, the completion path only
link-updates that row's metadata. These tests assert that contract.

Harness reality: the integration harness stubs ``run_agent_streamed``, so the
real specialist runtime (where inline persistence runs) is bypassed. We
therefore simulate the runtime's output: we persist a canonical row through the
real inline helper, then drive the endpoint with an event carrying that row's
id, exactly as the live runtime would emit it. This deterministically exercises
the completion-path plumbing (link-only, no duplicate) without a live model.

Design Part 6 integration scenarios covered:
- 2: streaming and non-streaming paths both link-only (no duplicate) for an
  event carrying a persisted id.
- 3: cancelling after a validated/persisted extraction leaves an inspectable row.
- 4: completing the turn after inline persistence creates no duplicate and links
  the final turn id into the row metadata.
"""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from sqlalchemy import select

from src.lib.curation_workspace.extraction_results import (
    persist_inline_validated_extraction_result,
)
from src.lib.curation_workspace.models import (
    CurationExtractionResultRecord as ExtractionResultModel,
)
from src.models.sql.chat_message import ChatMessage as ChatMessageModel
from src.schemas.curation_workspace import CurationExtractionSourceKind
from tests.chat_api_test_support import patch_chat_impl
from tests.integration.evidence_test_support import collect_sse_events

pytest_plugins = ["tests.integration.evidence_test_support"]


def _configure_stream_mocks(
    monkeypatch,
    *,
    run_agent_streamed,
    document_state_payload,
    tool_agent_map,
    check_cancel_signal=None,
) -> None:
    from src.api import chat_common, chat_stream

    chat_modules = (chat_common, chat_stream)

    patch_chat_impl(monkeypatch, chat_modules, "set_current_session_id", lambda _s: None)
    patch_chat_impl(monkeypatch, chat_modules, "set_current_user_id", lambda _u: None)
    patch_chat_impl(
        monkeypatch,
        chat_modules,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: document_state_payload),
    )
    patch_chat_impl(monkeypatch, chat_modules, "get_groups_from_provider_groups", lambda _g: [])
    patch_chat_impl(
        monkeypatch,
        chat_modules,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: dict(tool_agent_map),
    )

    async def _register_active_stream(session_id, user_id=None, stream_token=None):
        return True

    async def _unregister_active_stream(session_id, user_id=None, stream_token=None):
        return None

    async def _clear_cancel_signal(_session_id):
        return None

    async def _default_check_cancel_signal(_session_id) -> bool:
        return False

    patch_chat_impl(monkeypatch, chat_modules, "register_active_stream", _register_active_stream)
    patch_chat_impl(monkeypatch, chat_modules, "unregister_active_stream", _unregister_active_stream)
    patch_chat_impl(monkeypatch, chat_modules, "clear_cancel_signal", _clear_cancel_signal)
    patch_chat_impl(
        monkeypatch,
        chat_modules,
        "check_cancel_signal",
        check_cancel_signal or _default_check_cancel_signal,
    )
    patch_chat_impl(monkeypatch, chat_modules, "run_agent_streamed", run_agent_streamed)

    async def get_document_metadata(_user_id, _document_id, *, include_chunks):
        assert include_chunks is False
        return {"document": document_state_payload}

    patch_chat_impl(monkeypatch, chat_modules, "get_document", get_document_metadata)


def _canonical_gene_envelope(*, object_count: int = 1) -> dict:
    # This fixture supplies a canonical source, not an accepted review result.
    # Source capture below must preserve these values without inventing review.
    extracted_objects = [
        {
            "object_type": "gene_mention_evidence",
            "object_role": "curatable_unit",
            "pending_ref_id": f"gene-mention-{index}",
            "payload": {
                "mention": f"gene-{index}",
                "gene_symbol": f"sym-{index}",
                "primary_external_id": f"FB:FBgn{index:07d}",
                "taxon": "NCBITaxon:7227",
                "resolution_state": "resolved",
                "lookup_outcome": "matched",
                "validator_explanation": None,
            },
            "evidence_record_ids": [],
        }
        for index in range(1, object_count + 1)
    ]
    return {
        "envelope_id": f"envelope-inline-{object_count}",
        "domain_pack_id": "gene",
        "domain_pack_version": "0.1.0",
        "status": "extracted",
        "extracted_objects": extracted_objects,
        "validation_findings": [],
        "history": [],
        "metadata": {},
    }


def _persist_inline_row(*, document_id: str, session_id: str, trace_id: str, user_id: str):
    """Simulate the specialist runtime's inline durable write for this turn."""

    from src.lib.validation_history import runtime, store
    from src.schemas.domain_envelope import DomainEnvelope

    source = DomainEnvelope.model_validate(_canonical_gene_envelope(object_count=2))
    source.envelope_id = uuid4().hex
    source = runtime.capture_extraction(
        scope=store.HistoryScope(user_id, document_id, session_id),
        producer_id=trace_id,
        typed=source.model_dump(mode="json"),
        envelope=source,
        provenance={},
    )
    return persist_inline_validated_extraction_result(
        payload_json=source.model_dump(mode="json"),
        document_id=document_id,
        agent_key="gene",
        adapter_key="gene",
        tool_name="ask_gene_specialist",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id=session_id,
        trace_id=trace_id,
        user_id=user_id,
        builder_finalization={
            "builder_run_id": trace_id,
            "builder_invocation_id": "builder-invocation-inline-chat",
        },
        db=None,  # commit to the shared DB so the endpoint sees the row
    )


def _internal_extraction_result_event(persisted_ref, trace_id: str) -> dict:
    """Build the event the live runtime emits after inline persistence.

    Because it carries ``extraction_result_id``/``result_ref``, the completion
    path takes the link-only branch (no first insert).
    """

    return {
        "type": "INTERNAL_EXTRACTION_RESULT",
        "details": {
            "toolName": "ask_gene_specialist",
            "extraction_result_id": persisted_ref.extraction_result_id,
            "result_ref": persisted_ref.result_ref,
        },
        "internal": {
            "extraction_result_id": persisted_ref.extraction_result_id,
            "result_ref": persisted_ref.result_ref,
        },
    }


@pytest.mark.parametrize("summary_failed", [False, True])
def test_stream_completion_links_inline_row_without_duplicate(
    client, monkeypatch, test_db, evidence_integration_context, summary_failed
):
    """Scenario 4 (streaming): completion links the inline row, no duplicate."""

    session_id = f"inline-stream-link-session-{uuid4()}"
    turn_id = "inline-stream-link-turn"
    trace_id = "trace-inline-stream-link"
    document_id = evidence_integration_context["document_id"]

    persisted_ref = _persist_inline_row(
        document_id=document_id, session_id=session_id, trace_id=trace_id,
        user_id=evidence_integration_context["current_user_auth_sub"],
    )

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": trace_id}}
        yield _internal_extraction_result_event(persisted_ref, trace_id)
        yield {
            "type": "TEXT_MESSAGE_CONTENT",
            "data": {"content": "Found 2 gene mentions.", "trace_id": trace_id},
        }
        if summary_failed:
            yield {"type": "RUN_ERROR", "data": {"message": "Provider overloaded", "error_type": "ResponsesWebSocketError"}}
        else:
            yield {"type": "RUN_FINISHED", "data": {"response": "Found 2 gene mentions.", "trace_id": trace_id}}

    _configure_stream_mocks(
        monkeypatch,
        run_agent_streamed=_run_agent_streamed,
        document_state_payload={"id": document_id, "filename": "paper.pdf"},
        tool_agent_map={"ask_gene_specialist": "gene"},
    )

    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"message": "list genes", "session_id": session_id, "turn_id": turn_id},
    ) as stream_response:
        events = collect_sse_events(stream_response)
        assert stream_response.status_code == 200

    assert events[-1]["type"] == ("turn_failed" if summary_failed else "turn_completed")

    test_db.expire_all()
    rows = test_db.scalars(
        select(ExtractionResultModel).where(
            ExtractionResultModel.origin_session_id == session_id
        )
    ).all()
    # Exactly the one inline row -- the completion path did not first-insert.
    assert len(rows) == 1
    row = rows[0]
    original_payload = deepcopy(row.payload_json)
    assert str(row.id) == persisted_ref.extraction_result_id
    # The completion path link-updated final-turn metadata onto the existing row.
    final_turn = row.extraction_metadata.get("final_chat_turn")
    assert final_turn is not None
    assert final_turn["session_id"] == session_id
    assert final_turn["turn_id"] == turn_id


    if summary_failed:
        # Reload history, then retry the same turn: the runner must not execute again.
        history = client.get(f"/api/chat/history/{session_id}")
        assert history.status_code == 200, history.text
        assistant = next(message for message in history.json()["messages"] if message["role"] == "assistant")
        assert assistant["payload_json"]["terminal_state"] == "turn_failed"
        async def unexpected_runner(**kwargs):
            raise AssertionError("Failed turn replay must not repeat extraction")
            yield
        _configure_stream_mocks(monkeypatch, run_agent_streamed=unexpected_runner,
                                document_state_payload={"id": document_id, "filename": "paper.pdf"},
                                tool_agent_map={"ask_gene_specialist": "gene"})
        with client.stream("POST", "/api/chat/stream", json={
            "message": "list genes", "session_id": session_id, "turn_id": turn_id,
        }) as replay:
            replay_events = collect_sse_events(replay)
        assert replay_events[-1]["type"] == "turn_failed"
        test_db.expire_all()
        assert len(test_db.scalars(select(ExtractionResultModel).where(
            ExtractionResultModel.origin_session_id == session_id)).all()) == 1
        availability = client.get(f"/api/curation-workspace/documents/{document_id}/bootstrap-availability",
                                  params={"origin_session_id": session_id, "adapter_key": "gene"})
        assert availability.status_code == 200, availability.text
        assert availability.json()["eligible"] is True
        opened = client.post(f"/api/curation-workspace/documents/{document_id}/bootstrap",
                             json={"origin_session_id": session_id, "adapter_key": "gene"})
        assert opened.status_code == 200, opened.text
        review = opened.json()["session"]
        review_id = review["session_id"]
        reloaded = client.get(f"/api/curation-workspace/sessions/{review_id}")
        assert reloaded.status_code == 200, reloaded.text
        assert reloaded.json()["session_id"] == review_id
        test_db.expire_all()
        persisted_rows = test_db.scalars(select(ExtractionResultModel).where(
            ExtractionResultModel.origin_session_id == session_id)).all()
        # Bootstrap creates its normal curation-prep record, not a second extraction.
        source_rows = [record for record in persisted_rows if record.agent_key == "gene"]
        assert len(source_rows) == 1
        assert str(source_rows[0].id) == persisted_ref.extraction_result_id
        assert source_rows[0].payload_json == original_payload
        assert [record.agent_key for record in persisted_rows if record.agent_key != "gene"] == ["curation_prep"]



def test_non_stream_completion_links_inline_row_without_duplicate(
    client, monkeypatch, test_db, evidence_integration_context
):
    """Scenario 2 (non-streaming parity): same link-only behavior, no duplicate."""

    session_id = f"inline-nonstream-link-session-{uuid4()}"
    turn_id = "inline-nonstream-link-turn"
    trace_id = "trace-inline-nonstream-link"
    document_id = evidence_integration_context["document_id"]

    persisted_ref = _persist_inline_row(
        document_id=document_id, session_id=session_id, trace_id=trace_id,
        user_id=evidence_integration_context["current_user_auth_sub"],
    )

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": trace_id}}
        yield _internal_extraction_result_event(persisted_ref, trace_id)
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": "Found 2 gene mentions.", "trace_id": trace_id},
        }

    _configure_stream_mocks(
        monkeypatch,
        run_agent_streamed=_run_agent_streamed,
        document_state_payload={"id": document_id, "filename": "paper.pdf"},
        tool_agent_map={"ask_gene_specialist": "gene"},
    )

    response = client.post(
        "/api/chat",
        json={"message": "list genes", "session_id": session_id, "turn_id": turn_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["response"] == "Found 2 gene mentions."

    test_db.expire_all()
    rows = test_db.scalars(
        select(ExtractionResultModel).where(
            ExtractionResultModel.origin_session_id == session_id
        )
    ).all()
    assert len(rows) == 1
    row = rows[0]
    assert str(row.id) == persisted_ref.extraction_result_id
    final_turn = row.extraction_metadata.get("final_chat_turn")
    assert final_turn is not None
    assert final_turn["turn_id"] == turn_id


def test_cancel_after_inline_persistence_leaves_inspectable_row(
    client, monkeypatch, test_db, evidence_integration_context
):
    """Scenario 3: cancelling after a validated extraction leaves a durable row.

    The inline durable write happened inside the (simulated) specialist runtime
    BEFORE the stream is cancelled. The turn is interrupted before RUN_FINISHED,
    so the assistant row carries an interruption notice and the extraction row
    stays queryable/inspectable, which is the whole point of moving persistence inline.
    """

    session_id = f"inline-cancel-session-{uuid4()}"
    turn_id = "inline-cancel-turn"
    trace_id = "trace-inline-cancel"
    document_id = evidence_integration_context["document_id"]

    persisted_ref = _persist_inline_row(
        document_id=document_id, session_id=session_id, trace_id=trace_id,
        user_id=evidence_integration_context["current_user_auth_sub"],
    )

    check_calls = {"count": 0}

    async def _check_cancel_signal(_session_id) -> bool:
        # Cancel as the already-persisted extraction event arrives. Its reference
        # must still be attached to the interrupted turn.
        check_calls["count"] += 1
        return check_calls["count"] > 1

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": trace_id}}
        yield _internal_extraction_result_event(persisted_ref, trace_id)
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"content": "partial"}}
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": "never reached", "trace_id": trace_id},
        }

    _configure_stream_mocks(
        monkeypatch,
        run_agent_streamed=_run_agent_streamed,
        document_state_payload={"id": document_id, "filename": "paper.pdf"},
        tool_agent_map={"ask_gene_specialist": "gene"},
        check_cancel_signal=_check_cancel_signal,
    )

    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"message": "list genes", "session_id": session_id, "turn_id": turn_id},
    ) as stream_response:
        events = collect_sse_events(stream_response)
        assert stream_response.status_code == 200

    assert events[-1]["type"] == "turn_interrupted"

    test_db.expire_all()
    # The interruption notice remains alongside the durable extraction.
    chat_rows = test_db.scalars(
        select(ChatMessageModel)
        .where(ChatMessageModel.session_id == session_id)
        .order_by(ChatMessageModel.created_at.asc(), ChatMessageModel.message_id.asc())
    ).all()
    assert [row.role for row in chat_rows] == ["user", "assistant"]
    assert chat_rows[0].content == "list genes"
    assert chat_rows[1].payload_json["terminal_state"] == "turn_interrupted"
    assert "Extraction results were saved" in chat_rows[1].content

    # The inline-persisted extraction row survived cancellation and is queryable.
    rows = test_db.scalars(
        select(ExtractionResultModel).where(
            ExtractionResultModel.origin_session_id == session_id
        )
    ).all()
    assert len(rows) == 1
    assert str(rows[0].id) == persisted_ref.extraction_result_id
    assert len(rows[0].payload_json["extracted_objects"]) == 2
