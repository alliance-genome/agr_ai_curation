"""Integration tests for flow lifecycle and execute-flow SSE behavior.

These tests exercise a larger-scope path:
1) create flow via API
2) update/save flow via API
3) execute flow via SSE endpoint
4) validate persisted execution stats + streamed events
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import pytest
from tests.pdf_document_test_support import new_paper
from fastapi.testclient import TestClient


def _flow_definition(*, agent_id: str, agent_display_name: str, output_key: str = "final_output") -> dict:
    return {
        "version": "1.1",
        "entry_node_id": "task_input_1",
        "nodes": [
            {
                "id": "task_input_1",
                "type": "task_input",
                "position": {"x": 0, "y": 0},
                "data": {
                    "agent_id": "task_input",
                    "agent_display_name": "Initial Instructions",
                    "task_instructions": "Extract key curation-ready findings.",
                    "output_key": "task_input_text",
                },
            },
            {
                "id": "agent_1",
                "type": "agent",
                "position": {"x": 260, "y": 0},
                "data": {
                    "agent_id": agent_id,
                    "agent_display_name": agent_display_name,
                    "output_key": output_key,
                },
            },
        ],
        "edges": [
            {"id": "edge_1", "source": "task_input_1", "target": "agent_1"},
        ],
    }


def _sample_pdf_projection_flow_definition() -> dict:
    return {
        "version": "1.1",
        "entry_node_id": "task_input_1",
        "nodes": [
            {
                "id": "task_input_1",
                "type": "task_input",
                "position": {"x": 0, "y": 0},
                "data": {
                    "agent_id": "task_input",
                    "agent_display_name": "Initial Instructions",
                    "task_instructions": "Extract curation-ready gene findings from the loaded sample PDF.",
                    "output_key": "task_input_text",
                },
            },
            {
                "id": "agent_1",
                "type": "agent",
                "position": {"x": 260, "y": 0},
                "data": {
                    "agent_id": "gene_extractor",
                    "agent_display_name": "Gene Extractor",
                    "step_goal": "Extract gene candidates with evidence anchors.",
                    "output_key": "gene_candidates",
                },
            },
            {
                "id": "agent_2",
                "type": "output",
                "position": {"x": 520, "y": 0},
                "data": {
                    "agent_id": "json_formatter",
                    "agent_display_name": "JSON File Formatter",
                    "step_goal": "Export one row per gene candidate with evidence identifiers.",
                    "output_key": "gene_json_export",
                    "projection_plan": {
                        "format": "json",
                        "row_source": "object",
                        "json_shape": "rows",
                        "filters": [
                            {
                                "field_ref": "object.evidence_record_ids",
                                "op": "is_not_empty",
                            }
                        ],
                        "columns": [
                            {
                                "key": "gene",
                                "header": "Gene",
                                "field_ref": "object.label",
                            },
                            {
                                "key": "primary_external_id",
                                "header": "Primary External ID",
                                "field_ref": "object.payload.primary_external_id",
                            },
                            {
                                "key": "evidence_record_ids",
                                "header": "Evidence IDs",
                                "field_ref": "object.evidence_record_ids",
                            },
                        ],
                    },
                },
            },
        ],
        "edges": [
            {"id": "edge_1", "source": "task_input_1", "target": "agent_1"},
            {
                "id": "edge_2",
                "source": "agent_1",
                "target": "agent_2",
                "role": "output_attachment",
            },
        ],
    }


def _mixed_text_file_flow_definition() -> dict:
    definition = _sample_pdf_projection_flow_definition()
    definition["nodes"][1]["data"].update(
        {
            "agent_id": "pdf_extraction",
            "agent_display_name": "PDF Extraction",
            "step_goal": "Read the paper for downstream specialists.",
        }
    )
    definition["nodes"].insert(
        2,
        {
            "id": "priority",
            "type": "agent",
            "position": {"x": 520, "y": -120},
            "data": {
                "agent_id": "orthologs",
                "agent_display_name": "Paper Priority",
                "step_goal": "Summarize the paper priority for the curator.",
                "output_key": "paper_priority",
            },
        },
    )
    definition["edges"].insert(
        1,
        {
            "id": "priority_control",
            "source": "agent_1",
            "target": "priority",
            "role": "control_flow",
        },
    )
    return definition


def _sse_events(response) -> list[dict]:
    events: list[dict] = []
    for line in response.iter_lines():
        if not line:
            continue
        if line.startswith("data: "):
            event = json.loads(line[6:])
            events.append(event)
            if event.get("type") in {"FLOW_FINISHED", "RUN_ERROR"}:
                break
    return events


def _mark_fake_streaming_tool_complete(agent, *, output: str = "done") -> None:
    """Mirror the flow tool wrapper state update when runner calls are mocked.

    The production streaming tool wrapper records completed_steps before the
    output agent emits CHAT_OUTPUT_READY. These integration tests patch the
    runner itself, so the wrapper never executes unless we mark the state here.
    Keep this helper close to the fake streams so future test edits do not
    accidentally bypass the executor's incomplete-flow guard.
    """
    execution_state = getattr(agent, "_flow_execution_state", None)
    if not isinstance(execution_state, dict):
        return
    ordered_tool_names = execution_state.get("ordered_tool_names") or []
    next_tool_index = int(execution_state.get("next_tool_index") or 0)
    if next_tool_index >= len(ordered_tool_names):
        return
    tool_name = ordered_tool_names[next_tool_index]
    execution_state.setdefault("completed_steps", []).append(
        {
            "step": next_tool_index + 1,
            "agent_id": "chat_output",
            "agent_name": "Chat Output Agent",
            "tool_name": tool_name,
            "output": output,
            "output_preview": output,
            "evidence_records": [],
            "evidence_count": 0,
        }
    )
    execution_state["next_tool_index"] = next_tool_index + 1


def _sample_pdf_gene_envelope() -> dict:
    return {
        "envelope_id": "sample-fly-publication-gene-envelope",
        "domain_pack_id": "gene",
        "extracted_objects": [
            {
                # The gene pack's object type, as the gene validator resolved
                # it: its declared label is the model display label
                # (gene_symbol), not the paper mention.
                "object_type": "gene_mention_evidence",
                "pending_ref_id": "gene-crumb",
                "status": "candidate",
                "payload": {
                    "mention": "crumbs",
                    "gene_symbol": "crumb",
                    "primary_external_id": "FlyBase:FBgn0259211",
                    "taxon": "NCBITaxon:7227",
                    "resolution_state": "resolved",
                    "lookup_outcome": "matched",
                    "validator_explanation": None,
                },
                "evidence_record_ids": ["sample-pdf-ev-1"],
                "evidence_records": [
                    {
                        "evidence_record_id": "sample-pdf-ev-1",
                        "entity": "crumb",
                        "verified_quote": "The sample Fly publication discusses crumb-associated findings.",
                        "source": "sample_fly_publication.pdf",
                        "section": "Results",
                        "chunk_id": "sample-pdf-chunk-1",
                        "page": 1,
                    }
                ],
            }
        ],
    }


@contextmanager
def _patched_flow_runner(run_agent_streamed):
    with patch("src.api.chat_execute_flow.run_agent_streamed", run_agent_streamed), \
         patch("src.api.chat_common.run_agent_streamed", run_agent_streamed), \
         patch("src.lib.openai_agents.runner.run_agent_streamed", run_agent_streamed):
        yield


def _create_test_tables(db, tables):
    """Include FK dependencies so these tests also run on a fresh database."""
    from src.models.sql.database import Base

    tables = set(tables)
    while True:
        dependencies = {fk.column.table for table in tables for fk in table.foreign_keys}
        if dependencies <= tables:
            break
        tables.update(dependencies)
    Base.metadata.create_all(bind=db.get_bind(), tables=list(tables))


@pytest.fixture
def client(test_db, get_auth_mock, monkeypatch):
    """Create isolated app client with explicit auth + DB dependency overrides."""
    monkeypatch.setenv("OPENAI_API_KEY", os.getenv("OPENAI_API_KEY", "test-key"))
    monkeypatch.setenv("GROQ_API_KEY", os.getenv("GROQ_API_KEY", "test-key"))
    monkeypatch.setenv("LLM_PROVIDER_STRICT_MODE", "false")

    get_auth_mock.set_user("valid_user")

    from main import create_app
    from src.api.auth import _get_user_from_cookie_impl
    from src.lib.config.prompt_loader import load_prompts
    from src.lib.agent_studio.system_agent_sync import sync_system_agents
    from src.lib.prompts import cache as prompt_cache
    from src.models.sql.agent import Agent as UnifiedAgent
    from src.models.sql.agent import Project
    from src.models.sql.agent import ProjectMember
    from src.models.sql.chat_message import ChatMessage
    from src.models.sql.chat_session import ChatSession
    from src.models.sql.curation_flow import CurationFlow
    from src.models.sql.database import get_db
    from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
    from src.models.sql.pdf_document import PDFDocumentFile
    from src.models.sql.pdf_processing_job import PdfProcessingJob
    from src.models.sql.prompts import PromptExecutionLog, PromptTemplate
    from src.models.sql.user import User

    # Flow execution now resolves every step through the unified agents table
    # before the runner is invoked. Seed system agents in this isolated DB.
    _create_test_tables(
        test_db,
        tables=[
            User.__table__,
            PDFDocument.__table__,
            PDFDocumentFile.__table__,
            PdfProcessingJob.__table__,
            DocumentReferenceLink.__table__,
            Project.__table__,
            ProjectMember.__table__,
            UnifiedAgent.__table__,
            CurationFlow.__table__,
            ChatSession.__table__,
            ChatMessage.__table__,
            PromptTemplate.__table__,
            PromptExecutionLog.__table__,
        ],
    )
    load_prompts(db=test_db, force_reload=True)
    # The cached PromptTemplates belong to this test's session; restore the
    # process-wide cache so later tests never see them detached and expired.
    for name in ("_active_cache", "_version_cache", "_initialized", "_loaded_at"):
        monkeypatch.setattr(prompt_cache, name, getattr(prompt_cache, name))
    prompt_cache.initialize(test_db)
    sync_system_agents(test_db, force_reload=True)
    test_db.commit()

    app = create_app()

    def override_get_db():
        yield test_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[_get_user_from_cookie_impl] = get_auth_mock.get_user
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_flow_lifecycle_create_update_execute_stream_and_stats(client: TestClient):
    flow_name = f"it-flow-{uuid4().hex[:12]}"

    create_payload = {
        "name": flow_name,
        "description": "integration lifecycle test",
        "flow_definition": _flow_definition(
            agent_id="orthologs",
            agent_display_name="Ortholog Lookup",
        ),
    }
    create_resp = client.post("/api/flows", json=create_payload)
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    flow_id = created["id"]
    assert created["execution_count"] == 0

    update_payload = {
        "description": "integration lifecycle test (updated)",
        "flow_definition": _flow_definition(
            agent_id="orthologs",
            agent_display_name="Ortholog Lookup",
            output_key="final_output_updated",
        ),
    }
    update_resp = client.put(f"/api/flows/{flow_id}", json=update_payload)
    assert update_resp.status_code == 200, update_resp.text
    updated = update_resp.json()
    assert updated["description"] == "integration lifecycle test (updated)"
    assert updated["flow_definition"]["nodes"][1]["data"]["output_key"] == "final_output_updated"

    async def _fake_run_agent_streamed(**kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-it-flow"}}
        _mark_fake_streaming_tool_complete(kwargs.get("agent"), output="done")
        yield {"type": "CHAT_OUTPUT_READY", "data": {"response": "done"}}

    execute_payload = {
        "flow_id": flow_id,
        "session_id": f"session-{uuid4().hex[:10]}",
        "user_query": "Run this flow end-to-end",
    }
    with _patched_flow_runner(_fake_run_agent_streamed):
        with client.stream("POST", "/api/chat/execute-flow", json=execute_payload) as stream_resp:
            events = _sse_events(stream_resp)
            assert stream_resp.status_code == 200

    event_types = [event.get("type") for event in events]
    assert "FLOW_STARTED" in event_types
    assert "RUN_STARTED" in event_types
    assert "CHAT_OUTPUT_READY" in event_types
    assert "FLOW_FINISHED" in event_types

    flow_started = next(event for event in events if event.get("type") == "FLOW_STARTED")
    assert flow_started.get("flow_id") == flow_id
    assert flow_started.get("session_id") == execute_payload["session_id"]

    flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
    assert flow_finished.get("status") == "completed"

    get_resp = client.get(f"/api/flows/{flow_id}")
    assert get_resp.status_code == 200, get_resp.text
    fetched = get_resp.json()
    assert fetched["execution_count"] >= 1
    assert fetched["last_executed_at"] is not None


def test_execute_flow_persists_durable_history_and_replays_completed_turn(client: TestClient):
    flow_name = f"it-flow-replay-{uuid4().hex[:12]}"

    create_resp = client.post(
        "/api/flows",
        json={
            "name": flow_name,
            "description": "integration durable replay test",
            "flow_definition": _flow_definition(
                agent_id="orthologs",
                agent_display_name="Ortholog Lookup",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    flow_id = create_resp.json()["id"]

    session_id = f"session-{uuid4().hex[:10]}"
    turn_id = f"turn-{uuid4().hex[:10]}"
    runner_calls = 0

    async def _fake_run_agent_streamed(**kwargs):
        nonlocal runner_calls
        runner_calls += 1
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-it-flow-replay"}}
        _mark_fake_streaming_tool_complete(
            kwargs.get("agent"),
            output="Selected TP53 for highest evidence confidence.",
        )
        yield {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": "2026-02-26T00:00:03+00:00",
            "details": {"output": "Selected TP53 for highest evidence confidence."},
        }

    execute_payload = {
        "flow_id": flow_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "user_query": "Run this flow end-to-end",
    }

    with _patched_flow_runner(_fake_run_agent_streamed):
        with client.stream("POST", "/api/chat/execute-flow", json=execute_payload) as stream_resp:
            events = _sse_events(stream_resp)
            assert stream_resp.status_code == 200

    assert runner_calls == 1
    assert [event.get("type") for event in events] == [
        "FLOW_STARTED",
        "RUN_STARTED",
        "CHAT_OUTPUT_READY",
        "FLOW_FINISHED",
    ]
    assert all(event.get("turn_id") == turn_id for event in events)

    history_resp = client.get(f"/api/chat/history/{session_id}")
    assert history_resp.status_code == 200, history_resp.text
    history_payload = history_resp.json()
    assert [(message["role"], message["message_type"], message["turn_id"]) for message in history_payload["messages"]] == [
        ("user", "text", turn_id),
        ("flow", "flow_summary", turn_id),
    ]
    assert history_payload["messages"][1]["content"] == "Selected TP53 for highest evidence confidence."
    assert "_assistant_message" not in (history_payload["messages"][1]["payload_json"] or {})

    async def _unexpected_run_agent_streamed(**_kwargs):
        raise AssertionError("run_agent_streamed should not run for a completed replayed flow turn")
        yield  # pragma: no cover

    with _patched_flow_runner(_unexpected_run_agent_streamed):
        with client.stream("POST", "/api/chat/execute-flow", json=execute_payload) as stream_resp:
            replay_events = _sse_events(stream_resp)
            assert stream_resp.status_code == 200

    assert [event.get("type") for event in replay_events] == [
        "RUN_STARTED",
        "CHAT_OUTPUT_READY",
        "FLOW_FINISHED",
    ]
    assert all(event.get("turn_id") == turn_id for event in replay_events)
    assert replay_events[0]["trace_id"] == "trace-it-flow-replay"

    fetched = client.get(f"/api/flows/{flow_id}").json()
    assert fetched["execution_count"] == 1


def test_preferred_flow_stream_persists_supervisor_answer_and_file_across_history_reload_and_replay(
    client: TestClient,
):
    """Real Postgres persistence + history reload + replay for file-only flow with supervisor answer."""
    flow_name = f"it-tsv-answer-{uuid4().hex[:10]}"
    flow_definition = {
        "version": "1.1",
        "entry_node_id": "task_input_1",
        "nodes": [
            {
                "id": "task_input_1",
                "type": "task_input",
                "position": {"x": 0, "y": 0},
                "data": {
                    "agent_id": "task_input",
                    "agent_display_name": "Initial Instructions",
                    "task_instructions": "Extract reagents and save as TSV.",
                    "output_key": "task_input_text",
                },
            },
            {
                "id": "agent_1",
                "type": "agent",
                "position": {"x": 260, "y": 0},
                "data": {
                    "agent_id": "orthologs",
                    "agent_display_name": "Ortholog Lookup",
                    "output_key": "reagent_rows",
                },
            },
            {
                "id": "agent_2",
                "type": "output",
                "position": {"x": 520, "y": 0},
                "data": {
                    "agent_id": "tsv_formatter",
                    "agent_display_name": "TSV Formatter",
                    "output_key": "reagent_tsv",
                },
            },
        ],
        "edges": [
            {"id": "edge_1", "source": "task_input_1", "target": "agent_1"},
            {
                "id": "edge_2",
                "source": "agent_1",
                "target": "agent_2",
                "role": "output_attachment",
            },
        ],
    }
    create_resp = client.post(
        "/api/flows",
        json={
            "name": flow_name,
            "description": "integration file-only preferred flow answer persistence test",
            "flow_definition": flow_definition,
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    flow_id = create_resp.json()["id"]

    pref_resp = client.put(
        "/api/users/me/chat-route-preference",
        json={"mode": "flow", "flow_id": flow_id},
    )
    assert pref_resp.status_code == 200, pref_resp.text

    session_id = f"session-tsv-answer-{uuid4().hex[:10]}"
    turn_id = f"turn-tsv-answer-{uuid4().hex[:10]}"
    supervisor_answer = (
        "No re-embedding is needed; the supplemental spreadsheet is already indexed "
        "and the 148-row TSV is ready below."
    )
    file_details = {
        "file_id": f"file-{uuid4().hex[:10]}",
        "filename": "reagents.tsv",
        "format": "tsv",
        "download_url": "/api/files/reagents-tsv/download",
        "formatter_node_id": "agent_2",
        "source_node_id": "agent_1",
        "source_node_ids": ["agent_1"],
    }
    runner_calls = 0

    async def _fake_run_agent_streamed(**kwargs):
        nonlocal runner_calls
        runner_calls += 1
        agent = kwargs.get("agent")
        execution_state = getattr(agent, "_flow_execution_state", None)
        assert isinstance(execution_state, dict)
        assert execution_state["user_query_requires_answer"] is True
        ordered = execution_state["ordered_tool_names"]
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-it-tsv-answer"}}
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"content": "Provisional draft"}}
        execution_state["completed_steps"].append(
            {
                "step": 1,
                "node_id": "agent_1",
                "agent_id": "orthologs",
                "agent_name": "Ortholog Lookup",
                "tool_name": ordered[0],
                "output": "Extracted 148 reagents.",
                "output_preview": "Extracted 148 reagents.",
                "evidence_records": [],
                "evidence_count": 0,
            }
        )
        yield {"type": "TOOL_COMPLETE", "details": {"toolName": ordered[0]}}
        yield {"type": "FILE_READY", "details": file_details}
        execution_state["completed_steps"].append(
            {
                "step": 2,
                "node_id": "agent_2",
                "agent_id": "tsv_formatter",
                "agent_name": "TSV Formatter",
                "tool_name": ordered[1],
                "output": json.dumps({"status": "ok", **file_details}),
                "output_preview": "saved reagents.tsv",
                "evidence_records": [],
                "evidence_count": 0,
                "output_delivered": True,
            }
        )
        execution_state["next_tool_index"] = len(ordered)
        yield {"type": "TOOL_COMPLETE", "details": {"toolName": ordered[1]}}
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": supervisor_answer, "agents_used": ["TSV Formatter"]},
        }

    def _chat_stream_events(response) -> list[dict]:
        events: list[dict] = []
        for line in response.iter_lines():
            if line and line.startswith("data: "):
                events.append(json.loads(line[6:]))
        return events

    chat_payload = {
        "session_id": session_id,
        "turn_id": turn_id,
        "message": "Does the supplemental spreadsheet need re-embedding before exporting the TSV?",
    }

    try:
        with _patched_flow_runner(_fake_run_agent_streamed):
            with client.stream("POST", "/api/chat/stream", json=chat_payload) as stream_resp:
                assert stream_resp.status_code == 200
                live_events = _chat_stream_events(stream_resp)

        # Fresh HTTP reload from durable Postgres history.
        history_resp = client.get(f"/api/chat/history/{session_id}")
        assert history_resp.status_code == 200, history_resp.text
        messages = history_resp.json()["messages"]
        assert len(messages) == 3
        assert (messages[0]["role"], messages[0]["message_type"], messages[0]["turn_id"]) == (
            "user",
            "text",
            turn_id,
        )
        # Both rows commit in one transaction (same created_at, random UUID tie-break).
        response_rows = {
            (m["role"], m["message_type"]): m for m in messages[1:] if m["turn_id"] == turn_id
        }
        assert set(response_rows) == {("flow", "file_download"), ("assistant", "text")}
        file_row = response_rows[("flow", "file_download")]
        assistant_row = response_rows[("assistant", "text")]
        assert file_row["payload_json"]["type"] == "FILE_READY"
        assert file_row["payload_json"]["details"] == file_details
        assert assistant_row["content"] == supervisor_answer

        # Durable replay of the same turn_id must not re-run the flow.
        async def _unexpected_runner(**_kwargs):
            raise AssertionError("run_agent_streamed must not execute on replay")
            yield  # pragma: no cover

        with _patched_flow_runner(_unexpected_runner):
            with client.stream("POST", "/api/chat/stream", json=chat_payload) as replay_resp:
                assert replay_resp.status_code == 200
                replay_events = _chat_stream_events(replay_resp)

        assert runner_calls == 1
        for events in (live_events, replay_events):
            assert sum(e.get("type") == "FILE_READY" for e in events) == 1
            assert next(e["details"] for e in events if e.get("type") == "FILE_READY") == file_details
            text_events = [e for e in events if e.get("type") == "TEXT_MESSAGE_CONTENT"]
            assert [e["content"] for e in text_events] == [supervisor_answer]
            assert all(e.get("observer_reconcile") is True for e in text_events)
            assert events[-1].get("type") == "turn_completed"
            assert "Provisional draft" not in json.dumps(events)
    finally:
        client.delete("/api/users/me/chat-route-preference")


@pytest.mark.parametrize(
    ("domain_finalizer", "tools_module", "agent_key"),
    [
        (None, None, None),
        ("disease", "disease_builder_tools", "disease_extractor"),
        ("allele", "allele_builder_tools", "allele_extractor"),
        ("gene_expression", "agr_curation", "gene_expression_extraction"),
        ("gene", "gene_builder_tools", "gene_extractor"),
        ("phenotype", "phenotype_builder_tools", "phenotype_extractor"),
        ("go", "go_builder_tools", "rgd_go_paper_curator"),
        ("topic_entity_tag", "topic_entity_tag_builder_tools", "gene_expression_topic_tag"),
    ],
)
def test_execute_flow_saves_and_replays_finalized_empty_extraction(
    client, test_db, get_auth_mock, monkeypatch, request, domain_finalizer, tools_module, agent_key,
):
    """Exercise real result persistence, envelope checkpoint, and durable chat replay."""
    from src.lib.config.groups_loader import get_provider_to_group_mapping
    from src.lib.curation_workspace.extraction_results import build_extraction_envelope_candidate
    from src.lib.curation_workspace.models import (
        CurationExtractionResultRecord, DomainEnvelopeModel, DomainEnvelopeHistory,
        DomainEnvelopeObject, DomainEnvelopeProjectionIndex, DomainValidationFinding,
    )
    from src.lib.flows import executor
    from src.lib.openai_agents.extraction_builder_workspace import (
        ExtractionBuilderWorkspace, build_internal_extraction_result_event,
    )
    from src.models.sql.agent_run_history import AgentHistoryEvent
    from src.models.sql.pdf_document import PDFDocument
    from src.models.sql.user import User
    from src.models.sql.validation_history import ValidationCheckpoint

    tables = {
        model.__table__ for model in (
            AgentHistoryEvent, CurationExtractionResultRecord, DomainEnvelopeModel, DomainEnvelopeHistory,
            DomainEnvelopeObject, DomainEnvelopeProjectionIndex, DomainValidationFinding, ValidationCheckpoint,
        )
    }
    _create_test_tables(test_db, tables)
    document_id = uuid4()
    envelope_id = f"empty-{uuid4()}"

    def cleanup_persisted_fixture():
        # This test deliberately commits real extraction/checkpoint rows. Remove
        # those FK dependants before the shared fixture cleans up test users.
        test_db.rollback()
        for model in (DomainValidationFinding, DomainEnvelopeProjectionIndex,
                      DomainEnvelopeObject, DomainEnvelopeHistory, DomainEnvelopeModel):
            test_db.query(model).filter_by(envelope_id=envelope_id).delete(synchronize_session=False)
        test_db.query(CurationExtractionResultRecord).filter_by(document_id=document_id).delete(synchronize_session=False)
        test_db.query(PDFDocument).filter_by(id=document_id).delete(synchronize_session=False)
        test_db.commit()

    request.addfinalizer(cleanup_persisted_fixture)
    # The fixture PDF belongs to the authenticated caller, as in real flow runs.
    principal = asyncio.run(get_auth_mock.get_user())
    provider_group, expected_group_id = next(iter(get_provider_to_group_mapping().items()))
    monkeypatch.setattr(principal, "groups", [provider_group])
    owner = User(auth_sub=principal.uid, is_active=True)
    test_db.add(owner)
    test_db.flush()
    test_db.add(new_paper(id=document_id, user_id=owner.id, filename="empty-fixture.pdf",
                           file_path=f"/fixture/{document_id}.pdf", file_hash=document_id.hex * 2, file_size=1, page_count=1))
    test_db.commit()
    monkeypatch.setattr(executor.DocumentContext, "fetch", AsyncMock(return_value=SimpleNamespace(
        section_count=lambda: 0, hierarchy=None,
        to_agent_kwargs=lambda: {"document_id": str(document_id)},
    )))
    # Domain semantics are not under test; retain the real checkpoint and SQL paths.
    monkeypatch.setattr(
        "src.lib.curation_workspace.curation_prep_service._review_row_materializer_for_extraction_result",
        lambda *args, **kwargs: SimpleNamespace(materialize=lambda *args, **kwargs: []),
    )
    response = client.post("/api/flows", json={
        "name": f"it-empty-{uuid4().hex[:10]}",
        "flow_definition": _flow_definition(agent_id="orthologs", agent_display_name="Empty fixture"),
    })
    assert response.status_code == 201, response.text
    session_id, turn_id = f"session-{uuid4()}", f"turn-{uuid4()}"

    async def runner(**kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-empty-replay"}}
        agent = kwargs["agent"]
        _mark_fake_streaming_tool_complete(agent)
        step = agent._flow_execution_state["completed_steps"][-1]
        workspace = ExtractionBuilderWorkspace(run_id="empty-replay")
        workspace.upsert_candidate(candidate_id="materialized-empty", status="valid", staged_fields={
            "envelope_id": envelope_id, "domain_pack_id": "fixture.empty", "extracted_objects": [],
        })
        finalization = workspace.finalize(candidate_ids=["materialized-empty"], source_candidate_ids=[])
        if domain_finalizer:
            from datetime import datetime, timezone
            from importlib import import_module
            from src.lib.curation_workspace.domain_envelope_normalization import (
                domain_envelope_from_extraction_result,
            )
            from src.schemas.curation_workspace import CurationExtractionResultRecord as ResultSchema

            tools = import_module(f"agr_ai_curation_alliance.tools.{tools_module}")
            workspace = ExtractionBuilderWorkspace(run_id=f"empty-{domain_finalizer}-replay",
                                                   agent_id=agent_key)
            monkeypatch.setattr(tools, "get_active_extraction_builder_workspace", lambda: workspace)
            monkeypatch.setattr(tools, "get_active_evidence_records_snapshot", lambda: [])
            if domain_finalizer == "topic_entity_tag":
                # This direct call bypasses the SDK tool that binds the authenticated groups.
                assert kwargs["active_groups"] == [expected_group_id]
                monkeypatch.setattr(tools, "get_current_active_groups", lambda: tuple(kwargs["active_groups"]))
            assert getattr(tools, f"_finalize_{domain_finalizer}_extraction_impl")([]).status == "ok"
            finalization = workspace.finalization
            assert finalization is not None
            record = ResultSchema.model_validate(
                {"extraction_result_id": "empty-replay", "document_id": str(document_id),
                 "adapter_key": domain_finalizer, "agent_key": agent_key,
                 "source_kind": "flow", "candidate_count": 0, "payload_json": finalization.payload,
                 "created_at": datetime.now(timezone.utc), "metadata": {}}
            )
            canonical = domain_envelope_from_extraction_result(record, stored=False).model_copy(
                update={"envelope_id": envelope_id}
            )
            from dataclasses import replace
            finalization = replace(finalization, payload=canonical.model_dump(mode="json"))
        event = build_internal_extraction_result_event(
            tool_name=step["tool_name"], specialist_name="Empty fixture", finalization=finalization,
        )
        payload, audit = executor._internal_extraction_tool_output_with_audit_since(
            {"collected_events": [event], "collected_index": 0}, tool_name=step["tool_name"],
        )
        candidate = build_extraction_envelope_candidate(payload, agent_key="orthologs", adapter_key="fixture.empty")
        assert candidate is not None
        step.update(node_id="agent_1", candidate=candidate, agent_name="Empty fixture",
                    output=payload, output_preview=payload,
                    extraction_handoff_audit={**audit, "candidateExpected": True, "candidateBuilt": True,
                                              "adapterKeyResolved": True, "evidenceCount": 0, "step": 1})

    request = {"flow_id": response.json()["id"], "session_id": session_id, "turn_id": turn_id,
               "document_id": str(document_id), "user_query": "Run this flow"}
    with _patched_flow_runner(runner):
        with client.stream("POST", "/api/chat/execute-flow", json=request) as response:
            events = _sse_events(response)
    assert any(event["type"] == "FLOW_FINISHED" for event in events), events
    finished = next(event for event in events if event["type"] == "FLOW_FINISHED")
    assert finished["status"] == "completed", events
    result = test_db.query(CurationExtractionResultRecord).filter_by(origin_session_id=session_id).one()
    assert result.candidate_count == 0
    assert result.payload_json["extracted_objects"] == []
    checkpoint = test_db.get(DomainEnvelopeModel, envelope_id)
    assert checkpoint.envelope_json["extracted_objects"] == []
    assert finished["review_session_ids"] == []
    history = client.get(f"/api/chat/history/{session_id}").json()
    assert "zero objects" in history["messages"][-1]["content"]
    assert "no annotation was accepted" in history["messages"][-1]["content"]

    async def unexpected_runner(**kwargs):
        pytest.fail("A completed no-results turn must replay without another model run")
        yield

    with _patched_flow_runner(unexpected_runner):
        with client.stream("POST", "/api/chat/execute-flow", json=request) as response:
            replay = _sse_events(response)
    assert any(event["type"] == "CHAT_OUTPUT_READY" and "zero objects" in event["details"]["output"] for event in replay)
    assert test_db.query(CurationExtractionResultRecord).filter_by(origin_session_id=session_id).count() == 1


def test_execute_flow_persists_and_replays_terminal_specialist_text_with_file(
    client: TestClient,
    test_db,
    monkeypatch,
):
    from src.models.sql.user import User

    sample_pdf_path = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "sample_fly_publication.pdf"
    )
    document_id = uuid4()
    owner = User(auth_sub="test_valid_user_00u1abc2def4", is_active=True)
    test_db.add(owner)
    test_db.flush()
    test_db.add(
        new_paper(
            id=document_id,
            user_id=owner.id,
            filename="test_mixed_output.pdf",
            file_path=str(sample_pdf_path),
            file_hash="e" * 64,
            file_size=sample_pdf_path.stat().st_size,
            page_count=1,
        )
    )
    test_db.commit()
    async def _fake_document_context(document_id_arg, user_id_arg, *_args, **_kwargs):
        return SimpleNamespace(
            section_count=lambda: 1,
            to_agent_kwargs=lambda: {
                "document_id": document_id_arg,
                "user_id": user_id_arg,
            },
        )

    monkeypatch.setattr(
        "src.lib.flows.executor.DocumentContext.fetch",
        _fake_document_context,
    )

    flow_name = f"it-flow-mixed-output-{uuid4().hex[:12]}"
    create_resp = client.post(
        "/api/flows",
        json={
            "name": flow_name,
            "description": "integration mixed terminal output test",
            "flow_definition": _mixed_text_file_flow_definition(),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    flow_id = create_resp.json()["id"]
    session_id = f"session-{uuid4().hex[:10]}"
    turn_id = f"turn-{uuid4().hex[:10]}"
    runner_calls = 0

    async def _fake_run_agent_streamed(**kwargs):
        nonlocal runner_calls
        runner_calls += 1
        execution_state = kwargs["agent"]._flow_execution_state
        assert execution_state["ordered_tool_names"] == [
            "ask_pdf_extraction_specialist",
            "ask_orthologs_specialist",
            "ask_json_formatter_specialist",
        ]
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-it-mixed"}}
        steps = [
            {
                "step": 1,
                "node_id": "agent_1",
                "agent_id": "pdf_extraction",
                "agent_name": "PDF Extraction",
                "tool_name": "ask_pdf_extraction_specialist",
                "output": "Read the paper.",
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
            {
                "step": 2,
                "node_id": "priority",
                "agent_id": "orthologs",
                "agent_name": "Paper Priority",
                "tool_name": "ask_orthologs_specialist",
                "output": "Priority: High — relevant findings were found.",
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
            {
                "step": 3,
                "node_id": "agent_2",
                "agent_id": "json_formatter",
                "agent_name": "JSON File Formatter",
                "tool_name": "ask_json_formatter_specialist",
                "output": '{"file_id": "mixed-file"}',
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
        ]
        for step in steps[:2]:
            execution_state["completed_steps"].append(step)
            execution_state["next_tool_index"] = step["step"]
            yield {"type": "TOOL_COMPLETE", "details": {"toolName": step["tool_name"]}}
        yield {
            "type": "FILE_READY",
            "details": {
                "file_id": "mixed-file",
                "filename": "findings.json",
                "format": "json",
                "formatter_node_id": "agent_2",
                "source_node_id": "agent_1",
                "source_node_ids": ["agent_1"],
            },
        }
        execution_state["completed_steps"].append(steps[2])
        execution_state["next_tool_index"] = 3
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_json_formatter_specialist"},
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    execute_payload = {
        "flow_id": flow_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "document_id": str(document_id),
        "user_query": "Run the mixed output flow.",
    }
    with _patched_flow_runner(_fake_run_agent_streamed):
        with client.stream("POST", "/api/chat/execute-flow", json=execute_payload) as response:
            events = _sse_events(response)
            assert response.status_code == 200

    assert runner_calls == 1
    assert [event["type"] for event in events if event["type"] in {
        "CHAT_OUTPUT_READY", "FILE_READY"
    }] == ["CHAT_OUTPUT_READY", "FILE_READY"]
    assert sum(event["type"] == "FILE_READY" for event in events) == 1
    history = client.get(f"/api/chat/history/{session_id}").json()["messages"]
    summary = next(message for message in history if message["message_type"] == "flow_summary")
    assert summary["content"] == "Priority: High — relevant findings were found."

    async def _unexpected_runner(**_kwargs):
        raise AssertionError("completed mixed output turn must replay without execution")
        yield  # pragma: no cover

    with _patched_flow_runner(_unexpected_runner):
        with client.stream("POST", "/api/chat/execute-flow", json=execute_payload) as response:
            replay_events = _sse_events(response)
            assert response.status_code == 200

    replay_terminal_outputs = [
        event
        for event in replay_events
        if event["type"] in {"CHAT_OUTPUT_READY", "FILE_READY", "FLOW_FINISHED"}
    ]
    assert [event["type"] for event in replay_terminal_outputs] == [
        "CHAT_OUTPUT_READY",
        "FILE_READY",
        "FLOW_FINISHED",
    ]
    assert replay_terminal_outputs[0]["details"]["output"] == summary["content"]
    assert sum(event["type"] == "FILE_READY" for event in replay_events) == 1


def test_create_flow_rejects_unresolvable_agent(client: TestClient):
    flow_name = f"it-fail-flow-{uuid4().hex[:12]}"
    create_payload = {
        "name": flow_name,
        "description": "integration failure path",
        "flow_definition": _flow_definition(
            agent_id="unknown_agent_for_failure_path",
            agent_display_name="Unknown Agent",
        ),
    }
    create_resp = client.post("/api/flows", json=create_payload)
    assert create_resp.status_code == 422, create_resp.text
    detail = create_resp.json()["detail"]
    assert detail["artifact_kind"] == "flow"
    assert detail["phase"] == "save" and detail["valid"] is False
    finding = next(item for item in detail["findings"] if item["code"] == "unavailable_agent")
    assert finding["severity"] == "error"
    assert finding["node_id"] == "agent_1"
    assert finding["path"] == "flow_definition.nodes.agent_1.data.agent_id"
    assert finding["fix_hint"] == "Choose an agent from the current authenticated authoring catalog."


def test_execute_flow_projects_sample_pdf_artifact_to_runtime_json_file(
    client: TestClient,
    test_db,
    monkeypatch,
    request,
    tmp_path: Path,
):
    from src.lib.context import set_current_trace_id
    from src.lib.curation_workspace.extraction_results import ExtractionEnvelopeCandidate
    from src.lib.flows.executor import _build_terminal_flow_artifact_bundle
    from src.lib.flows.output_projection import (
        FlowOutputProjectionPlan,
        finalize_output_projection,
    )
    from src.lib.openai_agents.tools.file_output_tools import save_projected_file_output
    from src.models.sql.database import Base
    from src.models.sql.file_output import FileOutput
    from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument, PDFDocumentFile
    from src.models.sql.pdf_processing_job import PdfProcessingJob
    from src.models.sql.user import User

    sample_pdf_path = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "sample_fly_publication.pdf"
    )
    assert sample_pdf_path.exists()

    Base.metadata.create_all(
        bind=test_db.get_bind(),
        tables=[
            PDFDocument.__table__,
            PDFDocumentFile.__table__,
            PdfProcessingJob.__table__,
            DocumentReferenceLink.__table__,
            FileOutput.__table__,
        ],
    )
    monkeypatch.setenv("FILE_OUTPUT_STORAGE_PATH", str(tmp_path / "file_outputs"))
    async def _fake_document_context(document_id_arg, user_id_arg, *_args, **_kwargs):
        return SimpleNamespace(
            section_count=lambda: 1,
            to_agent_kwargs=lambda: {
                "document_id": document_id_arg,
                "user_id": user_id_arg,
            },
        )

    monkeypatch.setattr(
        "src.lib.flows.executor.DocumentContext.fetch",
        _fake_document_context,
    )
    monkeypatch.setattr(
        "src.lib.flows.executor._persist_flow_extraction_candidates_or_build_error",
        lambda **_kwargs: (True, None, None, []),
    )

    document_id = uuid4()
    envelope_id = "sample-export-" + uuid4().hex

    def cleanup_review_projection():
        from src.lib.curation_workspace.models import (
            DomainEnvelopeModel, DomainEnvelopeHistory, DomainEnvelopeObject,
            DomainEnvelopeProjectionIndex, DomainValidationFinding,
        )
        # Delete only this fixture's live projection before shared PDF cleanup.
        # Immutable validation facts and checkpoints remain in the disposable DB.
        test_db.rollback()
        for model in (DomainValidationFinding, DomainEnvelopeProjectionIndex,
                      DomainEnvelopeObject, DomainEnvelopeHistory, DomainEnvelopeModel):
            test_db.query(model).filter_by(envelope_id=envelope_id).delete(synchronize_session=False)
        test_db.commit()

    request.addfinalizer(cleanup_review_projection)
    owner = User(
        auth_sub="test_valid_user_00u1abc2def4",
        is_active=True,
    )
    test_db.add(owner)
    test_db.flush()
    test_db.add(
        new_paper(
            id=document_id,
            user_id=owner.id,
            filename="test_sample_fly_publication.pdf",
            file_path=str(sample_pdf_path),
            file_hash="f" * 64,
            file_size=sample_pdf_path.stat().st_size,
            page_count=1,
        )
    )
    test_db.commit()

    flow_name = f"it-flow-sample-pdf-projection-{uuid4().hex[:12]}"
    create_resp = client.post(
        "/api/flows",
        json={
            "name": flow_name,
            "description": "integration sample PDF projection test",
            "flow_definition": _sample_pdf_projection_flow_definition(),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    flow_id = create_resp.json()["id"]

    trace_id = "a" * 32

    async def _review_sample_source(payload):
        """Seed explicit review through the real required gene validation path.

        This test covers SSE/file plumbing with a deterministic external answer;
        the canonical runtime tests exercise the supervisor's model/tool loop.
        """
        from src.lib.domain_packs.validator_dispatch import prepare_validator_dispatch, ValidatorRuntimeContext
        from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
        from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
        from src.lib.validation_history import runtime, store
        from src.lib.validation_history.projection import read_published_projection
        from src.lib.validation_review import admission, decisions
        from src.lib.validation_review.validator_adapter import ValidatorAdapter, save_plan
        from src.schemas.domain_envelope import DomainEnvelope
        from tests.integration.persistence.test_chat_review_adapter import entries_for

        scope = store.HistoryScope(owner.auth_sub, str(document_id), execute_payload["session_id"])
        payload["envelope_id"] = envelope_id
        obj = payload["extracted_objects"][0]
        payload["metadata"] = {"evidence_records": obj.pop("evidence_records")}
        obj["status"] = "pending"
        obj["payload"].update({
            "gene_symbol": None, "primary_external_id": None, "taxon": None,
            "proposed_gene_symbol": "crumb", "proposed_primary_external_id": "FlyBase:FBgn0259211",
            "proposed_taxon": "NCBITaxon:7227", "resolution_state": "unresolved",
            "lookup_outcome": "not_validated", "identity_resolution_notes": ["Check the supplied crumb mention."],
        })
        source = DomainEnvelope.model_validate(payload)
        source = runtime.capture_extraction(scope=scope, producer_id=uuid4().hex,
            typed=source.model_dump(mode="json"), envelope=source, provenance={})
        context = ValidatorRuntimeContext(user_id=scope.owner_id, document_id=scope.document_id,
                                          authenticated_groups=())
        plan = prepare_validator_dispatch(source, resolve_curation_domain_pack_by_id("gene"), runtime_context=context)
        assert {job.match.binding.binding_id for job in plan.initial_jobs} == {"alliance_gene_reference_lookup"}
        plan_ref = save_plan(plan, context=context)
        aid, episode = plan.history_binding.artifact_id, plan.envelope.metadata["review_episode_id"]
        operation = admission.create_scope(scope, operation_id=uuid4().hex,
            kind="discovered_document_run", targets=0, episodes=0)
        admission.attach_episode(scope, artifact_id=aid, episode_id=episode, scope_id=operation)
        adapter = ValidatorAdapter(scope, aid, episode, plan_ref, authenticated_groups=())
        calls = []
        def answer(request, *, binding, **kwargs):
            calls.append(request)
            return {
                "status": "resolved", "request_id": request.request_id,
                "validator_binding_id": request.validator_binding_id,
                "validator_agent": request.validator_agent.model_dump(mode="json"),
                "target": request.target.model_dump(mode="json"),
                "resolved_values": {"curie": "FlyBase:FBgn0259211", "symbol": "crumb", "taxon": "NCBITaxon:7227"},
                "resolved_objects": [], "missing_expected_fields": [], "candidates": [],
                "lookup_attempts": [{"provider": "fixture", "method": "gene_lookup",
                    "query": dict(request.selected_inputs), "result_count": 1, "outcome": "success"}],
                "explanation": "Deterministic external lookup fixture.", "curator_message": None,
            }
        with monkeypatch.context() as provider:
            provider.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner", lambda: answer)
            await adapter.initial()
        assert len(calls) == 1
        checkpoint = DomainEnvelopeCheckpointRequest(project_key="alliance", envelope=plan.envelope,
            expected_revision=0, document_id=document_id, adapter_key="gene", source_extraction_result_id=uuid4())
        decisions.record_decisions(decisions.ReviewContext(scope, episode, "supervisor.validation_review"),
            checkpoint_request=checkpoint, operation_id="sample-review",
            entries=entries_for(SimpleNamespace(scope=scope, aid=aid), "accept"))
        from src.lib.validation_history.projection import latest_publication_reference
        selected, manifest = read_published_projection(scope, latest_publication_reference(scope, aid), finalized=True)
        assert manifest["ready"]
        assert selected.extracted_objects[0].payload["primary_external_id"] == "FlyBase:FBgn0259211"
        assert source.extracted_objects[0].payload["primary_external_id"] is None
        return source.model_dump(mode="json")

    async def _fake_run_agent_streamed(**kwargs):
        agent = kwargs["agent"]
        execution_state = agent._flow_execution_state
        ordered_tool_names = execution_state["ordered_tool_names"]
        assert ordered_tool_names == [
            "ask_gene_extractor_specialist",
            "ask_json_formatter_specialist",
        ]

        set_current_trace_id(trace_id)
        yield {"type": "RUN_STARTED", "data": {"trace_id": trace_id}}

        payload = _sample_pdf_gene_envelope()
        evidence_records = payload["extracted_objects"][0]["evidence_records"]
        payload = await _review_sample_source(payload)
        candidate = ExtractionEnvelopeCandidate(
            agent_key="gene_extractor",
            payload_json=payload,
            candidate_count=1,
            adapter_key="gene",
            conversation_summary="Seeded sample PDF gene artifact for projection.",
            metadata={
                "tool_name": ordered_tool_names[0],
                "flow_id": flow_id,
                "flow_name": flow_name,
                "step": 1,
                "agent_name": "Gene Extractor",
            },
        )
        execution_state["evidence_registry"].add_many(evidence_records)
        execution_state["completed_steps"].append(
            {
                "step": 1,
                "node_id": "agent_1",
                "agent_id": "gene_extractor",
                "agent_name": "Gene Extractor",
                "tool_name": ordered_tool_names[0],
                "output": json.dumps(payload),
                "output_preview": "Seeded sample PDF gene artifact.",
                "candidate": candidate,
                "evidence_records": evidence_records,
                "evidence_count": 1,
            }
        )
        execution_state["next_tool_index"] = 1
        yield {"type": "TOOL_COMPLETE", "details": {"toolName": ordered_tool_names[0]}}

        projection_flow_definition = _sample_pdf_projection_flow_definition()
        projection_plan = FlowOutputProjectionPlan.model_validate(
            projection_flow_definition["nodes"][2]["data"]["projection_plan"]
        )
        bundle = _build_terminal_flow_artifact_bundle(
            user_id=owner.auth_sub,
            agent_id="json_formatter",
            output_format="json",
            completed_steps=execution_state["completed_steps"],
            flow_name=flow_name,
            flow_run_id=None,
            document_id=str(document_id),
        )
        projection = finalize_output_projection(bundle, projection_plan)
        file_info = await save_projected_file_output(
            "json",
            projection,
            "sample_pdf_gene_export",
            "json_formatter",
        )
        formatter_result = json.dumps(file_info)
        execution_state["completed_steps"].append(
            {
                "step": 2,
                "node_id": "agent_2",
                "agent_id": "json_formatter",
                "agent_name": "JSON File Formatter",
                "tool_name": ordered_tool_names[1],
                "output": formatter_result,
                "output_preview": formatter_result,
                "evidence_records": [],
                "evidence_count": 0,
            }
        )
        execution_state["next_tool_index"] = 2
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": ordered_tool_names[1]},
        }
        yield {
            "type": "FILE_READY",
            "details": {
                **file_info,
                "formatter_node_id": "agent_2",
                "source_node_id": "agent_1",
                "formatter_label": "JSON File Formatter",
                "source_label": "Gene Extractor",
            },
        }

    execute_payload = {
        "flow_id": flow_id,
        "session_id": f"session-{uuid4().hex[:10]}",
        "turn_id": f"turn-{uuid4().hex[:10]}",
        "document_id": str(document_id),
        "user_query": "Run this sample PDF flow and export the gene evidence rows.",
    }
    with _patched_flow_runner(_fake_run_agent_streamed):
        with client.stream("POST", "/api/chat/execute-flow", json=execute_payload) as stream_resp:
            events = _sse_events(stream_resp)
            assert stream_resp.status_code == 200

    event_types = [event.get("type") for event in events]
    assert event_types == [
        "FLOW_STARTED",
        "RUN_STARTED",
        "TOOL_COMPLETE",
        "FLOW_STEP_EVIDENCE",
        "TOOL_COMPLETE",
        "FLOW_STEP_EVIDENCE",
        "FILE_READY",
        "FLOW_FINISHED",
    ]

    file_ready = next(event for event in events if event.get("type") == "FILE_READY")
    file_details = file_ready["details"]
    assert file_details["format"] == "json"
    assert file_details["download_url"].endswith("/download")

    flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
    assert flow_finished["status"] == "completed"
    assert flow_finished["document_id"] == str(document_id)
    assert flow_finished["total_evidence_records"] == 1

    test_db.expire_all()
    saved_file = test_db.query(FileOutput).filter(
        FileOutput.id == file_details["file_id"]
    ).one()
    assert saved_file.curator_id == "test_valid_user_00u1abc2def4"
    assert saved_file.session_id == execute_payload["session_id"]
    assert saved_file.trace_id == trace_id

    saved_rows = json.loads(Path(saved_file.file_path).read_text(encoding="utf-8"))
    assert saved_rows == [
        {
            "gene": "crumb",
            "primary_external_id": "FlyBase:FBgn0259211",
            "evidence_record_ids": ["sample-pdf-ev-1"],
        }
    ]
