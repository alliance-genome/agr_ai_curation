"""Tests for flow executor custom_instructions wiring."""
from tests.sdk_tool_context_support import tool_context
from src.lib.document_context import DocumentContext
from agents import RunConfig as SDKRunConfig

import asyncio
from copy import deepcopy
import importlib
import json
import logging
from types import SimpleNamespace
from uuid import UUID
import pytest
from tests.validation_history_unit_support import isolated_validation_history as isolated_validation_history

from unittest.mock import AsyncMock, MagicMock, patch

from agents import Agent, ModelSettings, function_tool


pytestmark = pytest.mark.usefixtures("isolated_validation_history", "nonhistorical_flow_papers")


def _executor_module():
    """Load flow executor lazily so monkeypatches target the active module instance."""
    return importlib.import_module("src.lib.flows.executor")


def _file_outputs_storage_module():
    """Load file-output storage lazily so exception assertions use the active module instance."""
    return importlib.import_module("src.lib.file_outputs.storage")


def _count_agent_ids(*args, **kwargs):
    return _executor_module()._count_agent_ids(*args, **kwargs)


def flow_requires_document(*args, **kwargs):
    return _executor_module().flow_requires_document(*args, **kwargs)


def get_all_agent_tools(*args, **kwargs):
    # Isolated step tests use synthetic noncanonical payloads/no persistence store.
    # Fresh inspection integration tests call the production wrapper explicitly.
    kwargs.setdefault("enable_result_inspection", False)
    return _executor_module().get_all_agent_tools(*args, **kwargs)


def get_non_extraction_step_tools(*args, **kwargs):
    """Ordering-only fixtures model plain analysis tools, with no source capture.

    Real extraction/review admission is exercised against PostgreSQL by
    test_flow_review_steps, rather than mocked away in those tests.
    """
    with patch("src.lib.flows.executor._flow_step_candidate_expected_sources", return_value=[]):
        return get_all_agent_tools(*args, **kwargs)


def stub_completed_review(monkeypatch, payload):
    """Isolate result formatting/inspection from the separately DB-tested review lifecycle."""
    from src.lib.validation_review.flow import FlowReview
    monkeypatch.setattr("src.lib.validation_review.flow_steps.claim", lambda *a, **kw: {"claimed": True, "step_id": "fixture-step"})
    monkeypatch.setattr("src.lib.validation_review.flow_steps.stop", lambda *a, **kw: None)
    async def completed(self):
        self.record = SimpleNamespace(metadata={"flow_review": {"episode_id": "fixture-episode"}, "idempotency_key": "fixture", "flow_step_key": "fixture"}, extraction_result_id="fixture")
        return SimpleNamespace(model_dump=lambda **kw: payload)
    monkeypatch.setattr(FlowReview, "finish_review", completed)


def get_stub_review_step_tools(*args, **kwargs):
    """Provide runtime identities for tests using stub_completed_review explicitly."""
    kwargs.setdefault("document_id", "11111111-1111-1111-1111-111111111111")
    kwargs.setdefault("user_id", "fixture-owner")
    kwargs.setdefault("session_id", "fixture-session")
    kwargs.setdefault("flow_run_id", "fixture-run")
    kwargs.setdefault("doc_context", DocumentContext(document_id=kwargs["document_id"], user_id=kwargs["user_id"]))
    result = get_all_agent_tools(*args, **kwargs)
    if len(result) == 4:
        result[3]["supervisor"] = SimpleNamespace()
    return result


def build_supervisor_instructions(*args, **kwargs):
    return _executor_module().build_supervisor_instructions(*args, **kwargs)


def create_flow_supervisor(*args, **kwargs):
    return _executor_module().create_flow_supervisor(*args, **kwargs)


async def execute_flow(*args, **kwargs):
    async for event in _executor_module().execute_flow(*args, **kwargs):
        yield event


def test_formatter_failure_reason_prefers_private_cannot_complete_payload():
    reason = _executor_module()._flow_formatter_failure_reason(
        {
            "output": "Generic formatter summary",
            "formatter_failure_output": json.dumps(
                {
                    "status": "cannot_complete",
                    "reason": "Saved rows do not have a reliable join key.",
                    "missing_data": "One extraction result must own all requested columns.",
                    "suggested_next_step": "Attach a formatter to each extractor.",
                }
            ),
        }
    )

    assert reason == (
        "Saved rows do not have a reliable join key. "
        "One extraction result must own all requested columns. "
        "Attach a formatter to each extractor."
    )


def test_internal_specialist_tool_output_finds_formatter_cannot_complete():
    events = [
        {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "formatter_cannot_complete"},
            "internal": {"tool_output": '{"status":"cannot_complete","reason":"no join"}'},
        }
    ]

    assert _executor_module()._internal_specialist_tool_output_since(
        {
            "live_events": events,
            "live_index": 0,
            "collected_events": [],
            "collected_index": 0,
        },
        tool_name="formatter_cannot_complete",
    ) == '{"status":"cannot_complete","reason":"no join"}'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_flow(nodes):
    """Create a mock CurationFlow with the given nodes list."""
    flow = MagicMock()
    flow.flow_definition = {
        "version": "1.1",
        "nodes": nodes,
        "edges": [
            {
                "id": f"edge_{index}",
                "source": nodes[index]["id"],
                "target": nodes[index + 1]["id"],
            }
            for index in range(len(nodes) - 1)
        ],
        "entry_node_id": nodes[0]["id"] if nodes else "",
    }
    flow.name = "Test Flow"
    flow.id = "11111111-1111-1111-1111-111111111111"
    return flow


def _make_output_attachment_flow(nodes, *, source_node_id, output_node_id):
    """Create a v1.1 flow with one formatter leaf and a continuing control path."""

    flow = _make_flow(nodes)
    source_node_ids = (
        [source_node_id] if isinstance(source_node_id, str) else list(source_node_id)
    )
    output_node_ids = [output_node_id] if isinstance(output_node_id, str) else list(output_node_id)
    output_node_id_set = set(output_node_ids)
    for node in nodes:
        if node["id"] in output_node_id_set:
            node["type"] = "output"
    control_nodes = [node for node in nodes if node["id"] not in output_node_id_set]
    attachment_pairs = (
        [(source_node_ids[0], attached_output_node_id) for attached_output_node_id in output_node_ids]
        if len(source_node_ids) == 1
        else [(attached_source_node_id, output_node_ids[0]) for attached_source_node_id in source_node_ids]
    )
    flow.flow_definition = {
        "version": "1.1",
        "nodes": nodes,
        "edges": [
            {
                "id": f"control_{index}",
                "source": control_nodes[index]["id"],
                "target": control_nodes[index + 1]["id"],
                "role": "control_flow",
            }
            for index in range(len(control_nodes) - 1)
        ]
        + [
            {
                "id": f"output_attachment_{index}",
                "source": attached_source_node_id,
                "target": attached_output_node_id,
                "role": "output_attachment",
            }
            for index, (attached_source_node_id, attached_output_node_id) in enumerate(
                attachment_pairs, start=1
            )
        ],
        "entry_node_id": control_nodes[0]["id"],
    }
    return flow


def test_ordered_executable_nodes_treats_validation_edges_as_sidecars():
    """Validation attachment targets should not become ordinary flow steps."""
    flow = MagicMock()
    flow.flow_definition = {
        "version": "1.1",
        "nodes": [
            _task_input_node(),
            _agent_node("extract_1", "gene_extractor", output_key="extract_output"),
            _agent_node("validator_1", "custom_validator", output_key="validator_output"),
            _agent_node("prep_1", "curation_prep", output_key="prep_output"),
        ],
        "edges": [
            {"id": "e1", "source": "node_task", "target": "extract_1"},
            {
                "id": "e2",
                "source": "extract_1",
                "target": "validator_1",
                "role": "validation_attachment",
                "satisfies_binding_id": "alliance.gene.identity",
            },
            {"id": "e3", "source": "extract_1", "target": "prep_1"},
        ],
        "entry_node_id": "node_task",
    }

    ordered = _executor_module()._get_ordered_executable_nodes(flow)

    assert [node["id"] for node in ordered] == ["extract_1", "prep_1"]


def test_legacy_v1_formatter_control_graph_is_rejected():
    """v1.0 formatter control steps are no longer executable."""

    flow = _make_flow(
        [
            _task_input_node(),
            _agent_node("extract_1", "allele_extractor"),
            _agent_node("output_1", "chat_output"),
        ]
    )
    flow.flow_definition["version"] = "1.0"

    with pytest.raises(
        ValueError,
        match="formatter_in_control_flow",
    ):
        _executor_module()._get_ordered_executable_nodes(flow)


def test_unbound_v1_1_formatter_remains_fail_closed():
    """A v1.1 formatter must be a typed output attachment."""

    flow = _make_flow(
        [
            _task_input_node(),
            _agent_node("extract_1", "allele_extractor"),
            _agent_node("output_1", "chat_output"),
        ]
    )
    flow.flow_definition["version"] = "1.1"

    with pytest.raises(
        ValueError,
        match="formatter_in_control_flow",
    ):
        _executor_module()._get_ordered_executable_nodes(flow)


def test_runtime_output_binding_preserves_multiple_strict_sources(monkeypatch):
    flow = _make_output_attachment_flow(
        [
            _task_input_node(),
            _agent_node("extract_1", "allele_extractor"),
            _agent_node("extract_2", "gene_extractor"),
            _agent_node("output_1", "csv_formatter"),
        ],
        source_node_id=["extract_1", "extract_2"],
        output_node_id="output_1",
    )

    monkeypatch.setattr(
        _executor_module(),
        "_resolve_flow_agent_entry",
        lambda agent_id, **_kwargs: {
            "category": "Output" if agent_id == "csv_formatter" else "Extraction",
            "subcategory": "Formatter" if agent_id == "csv_formatter" else "Domain",
        },
    )

    bindings = _executor_module()._runtime_output_sources_by_node_id(
        flow,
        db_user_id=None,
    )

    assert bindings == {"output_1": ("extract_1", "extract_2")}


@pytest.mark.parametrize(
    ("category", "output_schema_key", "is_active", "allowed"),
    [
        ("Validation", "GOTermResultEnvelope", True, True),
        ("Validation", None, True, False),
        ("Validation", "GOTermResultEnvelope", False, False),
        ("Custom", "GOTermResultEnvelope", True, False),
        ("General", "GOTermResultEnvelope", True, False),
    ],
)
def test_runtime_output_binding_accepts_only_typed_validation_sources(
    monkeypatch,
    category,
    output_schema_key,
    is_active,
    allowed,
):
    flow = _make_output_attachment_flow(
        [
            _task_input_node(),
            _agent_node("source_1", "source_agent"),
            _agent_node("output_1", "csv_formatter"),
        ],
        source_node_id="source_1",
        output_node_id="output_1",
    )

    monkeypatch.setattr(
        _executor_module(),
        "_resolve_flow_agent_entry",
        lambda agent_id, **_kwargs: {
            "category": "Output" if agent_id == "csv_formatter" else category,
            "subcategory": "Formatter" if agent_id == "csv_formatter" else "",
            "output_schema_key": (
                None if agent_id == "csv_formatter" else output_schema_key
            ),
            "is_active": True if agent_id == "csv_formatter" else is_active,
        },
    )

    if allowed:
        assert _executor_module()._runtime_output_sources_by_node_id(
            flow,
            db_user_id=None,
        ) == {"output_1": ("source_1",)}
    else:
        with pytest.raises(
            _executor_module().FlowTerminalOutputProjectionError,
            match="typed validation agent",
        ):
            _executor_module()._runtime_output_sources_by_node_id(
                flow,
                db_user_id=None,
            )


def test_resolved_flow_agent_entry_rejects_unresolvable_validation_schema(monkeypatch):
    monkeypatch.setattr(
        _executor_module(),
        "get_agent_metadata",
        lambda _agent_id, **_kwargs: {
            "display_name": "Broken Validator",
            "category": "Validation",
            "output_schema_key": "MissingValidatorResult",
            "is_active": True,
        },
    )
    monkeypatch.setattr(
        _executor_module(),
        "resolve_output_schema",
        lambda _schema_key: None,
    )

    entry = _executor_module()._resolve_flow_agent_entry("broken_validator")

    assert entry is not None
    assert entry["produces_flow_artifacts"] is False
    assert _executor_module().agent_can_source_output_attachment(entry) is False


@pytest.mark.parametrize("retired_alias", ["gene", "allele", "chemical"])
def test_flow_executor_rejects_retired_validator_alias(retired_alias, monkeypatch):
    from src.lib.agent_studio.catalog_service import get_active_visible_agent_metadata

    monkeypatch.setattr(
        _executor_module(),
        "get_agent_metadata",
        get_active_visible_agent_metadata,
    )
    assert _executor_module()._resolve_flow_agent_entry(retired_alias) is None


def test_terminal_formatter_bundle_filters_all_and_only_bound_sources(monkeypatch):
    captured_steps = []
    expected_bundle = SimpleNamespace(
        artifacts=[SimpleNamespace(), SimpleNamespace()]
    )

    def _build_bundle(*, completed_steps, **_kwargs):
        captured_steps.extend(completed_steps)
        return expected_bundle

    monkeypatch.setattr(
        _executor_module(),
        "build_flow_output_artifact_bundle",
        _build_bundle,
    )
    completed_steps = [
        {"node_id": "extract_1"},
        {"node_id": "unbound_extract"},
        {"node_id": "extract_2"},
        {"node_id": "output_1"},
    ]

    bundle = _executor_module()._build_terminal_flow_artifact_bundle(
        agent_id="csv_formatter",
        output_format="csv",
        completed_steps=completed_steps,
        flow_name="Multi-source flow",
        source_node_ids=("extract_1", "extract_2"),
    )

    assert bundle is expected_bundle
    assert [step["node_id"] for step in captured_steps] == [
        "extract_1",
        "extract_2",
    ]


def test_terminal_formatter_bundle_fails_closed_when_any_bound_source_is_missing(
    monkeypatch,
):
    monkeypatch.setattr(
        _executor_module(),
        "build_flow_output_artifact_bundle",
        lambda **_kwargs: SimpleNamespace(artifacts=[SimpleNamespace()]),
    )

    with pytest.raises(
        _executor_module().FlowTerminalOutputProjectionError,
        match=r"invalid source node\(s\): 'extract_2' \(0\)",
    ):
        _executor_module()._build_terminal_flow_artifact_bundle(
            agent_id="csv_formatter",
            output_format="csv",
            completed_steps=[{"node_id": "extract_1"}],
            flow_name="Multi-source flow",
            source_node_ids=("extract_1", "extract_2"),
        )


def test_terminal_formatter_bundle_fails_closed_when_a_source_has_no_artifact(
    monkeypatch,
):
    monkeypatch.setattr(
        _executor_module(),
        "build_flow_output_artifact_bundle",
        lambda **_kwargs: SimpleNamespace(artifacts=[SimpleNamespace()]),
    )

    with pytest.raises(
        _executor_module().FlowTerminalOutputProjectionError,
        match="expected one artifact per bound source",
    ):
        _executor_module()._build_terminal_flow_artifact_bundle(
            agent_id="csv_formatter",
            output_format="csv",
            completed_steps=[
                {"node_id": "extract_1"},
                {"node_id": "extract_2"},
            ],
            flow_name="Multi-source flow",
            source_node_ids=("extract_1", "extract_2"),
        )


def test_migrated_default_task_instruction_preserves_legacy_user_query_behavior():
    """The synthetic Task Input must not augment runs that already have a query."""

    task = _task_input_node()
    task["data"]["task_instructions"] = "Execute the 'Test Flow' curation workflow."
    flow = _make_flow([task, _agent_node("extract_1", "gene")])
    flow.flow_definition["task_instructions_default_only"] = True

    with_query = _executor_module().build_flow_prompt(
        flow,
        user_query="Curate only the selected paper.",
    )
    without_query = _executor_module().build_flow_prompt(flow)
    step_query = _executor_module()._build_flow_step_query(
        flow=flow,
        node_data=flow.flow_definition["nodes"][1]["data"],
        step_number=1,
        agent_name="Gene Specialist",
        user_query="Curate only the selected paper.",
        document_id=None,
        document_name=None,
    )
    step_query_without_request = _executor_module()._build_flow_step_query(
        flow=flow,
        node_data=flow.flow_definition["nodes"][1]["data"],
        step_number=1,
        agent_name="Gene Specialist",
        user_query=None,
        document_id=None,
        document_name=None,
    )

    assert "User Query: Curate only the selected paper." in with_query
    assert "Task Instructions:" not in with_query
    assert "Task Instructions:" in without_query
    assert "Execute the 'Test Flow' curation workflow." in without_query
    assert "Curator run request:\nCurate only the selected paper." in step_query
    assert "Execute the 'Test Flow' curation workflow." not in step_query
    assert "Execute the 'Test Flow' curation workflow." not in step_query_without_request
    assert _executor_module()._build_flow_conversation_summary(
        flow,
        "Curate only the selected paper.",
    ) == "Curate only the selected paper."
    assert _executor_module()._build_flow_conversation_summary(flow, None) == (
        "Run flow 'Test Flow'"
    )


def test_validation_groups_from_node_data_rejects_unexpected_group_type():
    """Malformed validation group values should fail instead of being ignored."""
    with pytest.raises(ValueError, match="Unexpected validation group type: str"):
        _executor_module()._validation_groups_from_node_data(
            {"validation_groups": ["not-a-group"]}
        )


def _agent_node(
    node_id,
    agent_id,
    custom_instructions=None,
    step_goal=None,
    display_name=None,
    include_evidence=None,
    output_key=None,
    output_filename_template=None,
    validation_attachments=None,
    validation_groups=None,
):
    """Build a minimal agent node dict."""
    data = {
        "agent_id": agent_id,
        "agent_display_name": display_name or agent_id.title(),
        "output_key": output_key or f"{node_id}_out",
    }
    if custom_instructions is not None:
        data["custom_instructions"] = custom_instructions
    if step_goal is not None:
        data["step_goal"] = step_goal
    if include_evidence is not None:
        data["include_evidence"] = include_evidence
    if output_filename_template is not None:
        data["output_filename_template"] = output_filename_template
    if validation_attachments is not None:
        data["validation_attachments"] = validation_attachments
    if validation_groups is not None:
        data["validation_groups"] = validation_groups
    return {
        "id": node_id,
        "type": "agent",
        "position": {"x": 0, "y": 0},
        "data": data,
    }


def _task_input_node(task_instructions="Do the thing", output_key="task_out"):
    """Build a task_input node dict."""
    return {
        "id": "node_task",
        "type": "task_input",
        "position": {"x": 0, "y": 0},
        "data": {
            "agent_id": "task_input",
            "agent_display_name": "Task Input",
            "output_key": output_key,
            "task_instructions": task_instructions,
        },
    }


def _validation_attachment(
    attachment_id: str,
    *,
    state: str = "active",
    enabled: bool = True,
    required: bool = True,
    export_blocking: bool = False,
    validator_binding_id: str | None = "binding-1",
) -> dict:
    return {
        "attachment_id": attachment_id,
        "domain_pack_id": "fixture.validation",
        "validator_id": attachment_id,
        "validator_binding_id": validator_binding_id,
        "state": state,
        "scope": "field",
        "object_type": "GeneAssertion",
        "field_path": "gene.identifier",
        "required": required,
        "export_blocking": export_blocking,
        "enabled": enabled,
    }


def _make_evidence_record(
    entity: str,
    *,
    verified_quote: str,
    page: int = 1,
    section: str = "Results",
    chunk_id: str = "chunk-1",
):
    """Build a normalized evidence-record fixture."""
    from src.lib.openai_agents.evidence_summary import build_evidence_record_id

    record = {
        "entity": entity,
        "verified_quote": verified_quote,
        "page": page,
        "section": section,
        "chunk_id": chunk_id,
    }
    record["evidence_record_id"] = build_evidence_record_id(evidence_record=record)
    return record


def _structured_step_output(
    label: str,
    *,
    actor: str = "gene_expression_specialist",
    destination: str = "gene_expression",
    evidence_records=None,
):
    """Build a single finding that references every supplied evidence record."""

    records = list(evidence_records or [])
    return {
        "actor": actor,
        "destination": destination,
        "confidence": 0.9,
        "reasoning": "done",
        "items": [{
            "label": label,
            "evidence_record_ids": [record["evidence_record_id"] for record in records],
        }],
        "raw_mentions": [],
        "exclusions": [],
        "ambiguities": [],
        "evidence_records": records,
        "run_summary": {
            "candidate_count": 1,
            "kept_count": 1,
            "excluded_count": 0,
            "ambiguous_count": 0,
            "warnings": [],
        },
    }


def _make_completed_step(
    *,
    agent_id: str,
    agent_name: str,
    tool_name: str,
    step: int,
    adapter_key: str,
    payload: dict,
    conversation_summary: str = "Extract findings",
    evidence_records=None,
):
    """Build one completed-step entry matching flow executor state."""

    step_evidence_records = list(evidence_records or [])
    return {
        "step": step,
        "agent_id": agent_id,
        "agent_name": agent_name,
        "tool_name": tool_name,
        "output": json.dumps(payload),
        "output_preview": json.dumps(payload),
        "candidate": _executor_module().ExtractionEnvelopeCandidate(
            agent_key=agent_id,
            payload_json=payload,
            candidate_count=payload.get("run_summary", {}).get("candidate_count", 0),
            adapter_key=adapter_key,
            conversation_summary=conversation_summary,
            metadata={
                "tool_name": tool_name,
                "flow_id": "11111111-1111-1111-1111-111111111111",
                "flow_name": "Test Flow",
                "step": step,
                "agent_name": agent_name,
            },
        ),
        "evidence_records": step_evidence_records,
        "evidence_count": len(step_evidence_records),
    }


def _make_extraction_handoff_audit(
    *,
    step: int,
    tool_name: str,
    agent_id: str,
    agent_name: str,
    adapter_key: str,
    candidate_built: bool = True,
    candidate_reject_reason: str | None = None,
    adapter_key_resolved: bool = True,
    evidence_count: int = 1,
    internal_payload_found: bool = True,
):
    """Build a compact extraction handoff audit fixture."""

    return {
        "step": step,
        "toolName": tool_name,
        "agentId": agent_id,
        "agentName": agent_name,
        "candidateExpected": True,
        "candidateExpectedFrom": ["catalog_curation_metadata"],
        "curationAdapterKey": adapter_key,
        "internalEventEmitted": internal_payload_found,
        "internalEventMatchedTool": internal_payload_found,
        "internalEventFoundByFlow": internal_payload_found,
        "internalPayloadFound": internal_payload_found,
        "internalPayloadSource": "live_events" if internal_payload_found else None,
        "internalEventSources": ["live_events"] if internal_payload_found else [],
        "internalEventToolNames": [tool_name] if internal_payload_found else [],
        "builderFinalizationSeen": internal_payload_found,
        "candidateBuilt": candidate_built,
        "candidateRejectReason": candidate_reject_reason,
        "adapterKeyResolved": adapter_key_resolved,
        "evidenceCount": evidence_count,
        "persistenceAttempted": False,
        "persistedResultCount": None,
    }


def _recording_persist_idempotent_extraction_results(persisted_requests=None):
    """Build a test double that records requests and returns persistence responses."""

    recorded_requests = persisted_requests if persisted_requests is not None else []

    def _persist(requests, *, db=None):
        _ = db
        recorded_requests.extend(requests)
        return [
            SimpleNamespace(
                extraction_result=SimpleNamespace(
                    extraction_result_id=f"11111111-1111-1111-1111-{index + 1:012d}",
                    document_id=request.document_id,
                    adapter_key=request.adapter_key,
                    agent_key=request.agent_key,
                    source_kind=request.source_kind,
                    origin_session_id=request.origin_session_id,
                    trace_id=request.trace_id,
                    flow_run_id=request.flow_run_id,
                    user_id=request.user_id,
                    candidate_count=request.candidate_count,
                    conversation_summary=request.conversation_summary,
                    payload_json=request.payload_json,
                    metadata=dict(request.metadata),
                )
            )
            for index, request in enumerate(requests)
        ]

    return _persist


def _make_flow_execution_state(*completed_steps, ordered_tool_names=None):
    """Build executor flow state with evidence registry populated from steps."""

    registry = _executor_module()._EvidenceRegistry()
    for step in completed_steps:
        registry.add_many(step.get("evidence_records") or [])
    ordered = list(
        ordered_tool_names
        if ordered_tool_names is not None
        else [
            str(step.get("tool_name") or "").strip()
            for step in completed_steps
            if str(step.get("tool_name") or "").strip()
        ]
    )
    return {
        "ordered_tool_names": ordered,
        "next_tool_index": len(completed_steps),
        "completed_steps": list(completed_steps),
        "evidence_registry": registry,
        "inspected_result_refs": set(),
    }


def test_evidence_gates_honor_a_declared_exception_and_nothing_else():
    from src.lib.flows import executor

    audit = {"candidateExpected": True, "candidateBuilt": True, "adapterKeyResolved": True,
             "evidenceCount": 0}

    assert executor._flow_candidate_reject_reason(
        candidate=object(), candidate_expected=True, used_internal_extraction_payload=True,
        adapter_key_resolved=True, evidence_count=0, evidence_optional=True,
    ) is None
    assert executor._flow_candidate_reject_reason(
        candidate=object(), candidate_expected=True, used_internal_extraction_payload=True,
        adapter_key_resolved=True, evidence_count=0,
    ) == "evidence_records_empty"
    assert executor._flow_expected_extraction_handoff_failures(
        [{"extraction_handoff_audit": {**audit, "evidenceOptional": True}}]
    ) == []
    failures = executor._flow_expected_extraction_handoff_failures(
        [{"extraction_handoff_audit": audit}]
    )
    assert [failure["reason"] for failure in failures] == ["evidence_records_empty"]


def _finalized_empty_step(monkeypatch=None):
    from src.lib.openai_agents.extraction_builder_workspace import (
        ExtractionBuilderWorkspace, build_internal_extraction_result_event,
    )
    executor = _executor_module()
    workspace = ExtractionBuilderWorkspace(run_id="empty-run")
    payload = {"envelope_id": "empty-envelope", "domain_pack_id": "gene", "extracted_objects": []}
    workspace.upsert_candidate(candidate_id="materialized-empty", staged_fields=payload, status="valid")
    finalization = workspace.finalize(candidate_ids=["materialized-empty"], source_candidate_ids=[])
    if monkeypatch is not None:
        from dataclasses import replace
        from agr_ai_curation_alliance.tools import disease_builder_tools
        from agr_ai_curation_alliance.domain_packs.disease.conversion import disease_extraction_output_to_pending_envelope

        workspace = ExtractionBuilderWorkspace(run_id="empty-disease", agent_id="disease_extractor")
        monkeypatch.setattr(disease_builder_tools, "get_active_extraction_builder_workspace", lambda: workspace)
        monkeypatch.setattr(disease_builder_tools, "get_active_evidence_records_snapshot", lambda: [])
        assert disease_builder_tools._finalize_disease_extraction_impl([]).status == "ok"
        finalization = workspace.finalization
        envelope = disease_extraction_output_to_pending_envelope(finalization.payload, envelope_id="empty-envelope")
        finalization = replace(finalization, payload=envelope.model_dump(mode="json"))
    event = build_internal_extraction_result_event(
        tool_name="ask_gene_specialist", specialist_name="Gene", finalization=finalization,
    )
    raw, audit = executor._internal_extraction_tool_output_with_audit_since(
        {"collected_events": [event], "collected_index": 0}, tool_name="ask_gene_specialist",
    )
    step = _make_completed_step(
        agent_id="gene", agent_name="Gene", tool_name="ask_gene_specialist", step=1,
        adapter_key="gene", payload=json.loads(raw),
    )
    step["node_id"] = "n1"
    step["extraction_handoff_audit"] = {
        **_make_extraction_handoff_audit(step=1, tool_name="ask_gene_specialist", agent_id="gene",
                                       agent_name="Gene", adapter_key="gene", evidence_count=0),
        **audit,
    }
    return step, event


@pytest.mark.parametrize("corruption", [None, "unfinalized", "errors", "missing_payload", "malformed", "nonempty_source"])
def test_finalized_empty_contract_is_explicit_and_fail_closed(corruption):
    executor = _executor_module()
    step, event = _finalized_empty_step()
    internal = event["internal"]
    if corruption == "unfinalized":
        internal["builder_finalization"]["status"] = "active"
    elif corruption == "errors":
        internal["builder_finalization"]["validation_errors"] = [{"message": "invalid"}]
    elif corruption == "missing_payload":
        internal["tool_output"] = None
    elif corruption == "malformed":
        internal["tool_output"] = '{"extracted_objects": []}'
    elif corruption == "nonempty_source":
        internal["builder_finalization"]["source_candidate_ids"] = ["unfinished-object"]
    _, audit = executor._internal_extraction_tool_output_with_audit_since(
        {"collected_events": [event], "collected_index": 0}, tool_name="ask_gene_specialist",
    )
    assert bool(audit.get("finalizedEmptyExtraction")) is (corruption is None)
    reason = executor._flow_candidate_reject_reason(
        candidate=step["candidate"], candidate_expected=True, used_internal_extraction_payload=True,
        adapter_key_resolved=True, evidence_count=0,
        finalized_empty_extraction=audit.get("finalizedEmptyExtraction") is True,
    )
    assert reason == (None if corruption is None else "evidence_records_empty")
    assert executor._flow_candidate_reject_reason(
        candidate=step["candidate"], candidate_expected=True, used_internal_extraction_payload=True,
        adapter_key_resolved=False, evidence_count=0, finalized_empty_extraction=True,
    ) == "missing_adapter_key"


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("attached", [False, True])
@pytest.mark.parametrize("raw_summary", [False, True])
@pytest.mark.parametrize("disease_finalizer", [False, True])
async def test_flow_preserves_finalized_empty_and_sibling_output(monkeypatch, mixed, attached, raw_summary, disease_finalizer):
    executor = _executor_module()
    empty, _ = _finalized_empty_step(monkeypatch if disease_finalizer else None)
    steps = [empty]
    nodes = [_task_input_node(), _agent_node("n1", "gene", step_goal="Extract genes")]
    if mixed:
        evidence = [_make_evidence_record("allele", verified_quote="An allele was reported.")]
        sibling = _make_completed_step(
            agent_id="allele", agent_name="Allele", tool_name="ask_allele_specialist", step=2,
            adapter_key="allele", payload=_structured_step_output("allele", evidence_records=evidence),
            evidence_records=evidence,
        )
        sibling["extraction_handoff_audit"] = _make_extraction_handoff_audit(
            step=2, tool_name="ask_allele_specialist", agent_id="allele", agent_name="Allele", adapter_key="allele",
        )
        sibling["node_id"] = "n2"
        steps.append(sibling)
        nodes.append(_agent_node("n2", "allele", step_goal="Extract alleles"))
    flow = _make_flow(nodes)
    if attached:
        nodes.append(_agent_node("formatter", "csv_formatter"))
        steps.append({"step": len(steps) + 1, "node_id": "formatter", "agent_id": "csv_formatter",
                      "tool_name": "ask_csv_formatter_specialist", "output": "No rows to format.", "candidate": None})
        flow = _make_output_attachment_flow(nodes, source_node_id="n1", output_node_id="formatter")
    supervisor = MagicMock()
    supervisor._flow_unavailable_steps = []
    supervisor._flow_execution_state = _make_flow_execution_state(*steps)
    # No typed output has been delivered here (including empty-only branches).
    # The SDK must still ask for the answer used by the emitter below.
    last_result = SimpleNamespace(tool=SimpleNamespace(name=steps[-1]["tool_name"]))
    assert not executor._finish_after_output_delivery(
        supervisor._flow_execution_state, [], None, [last_result],
    ).is_final_output
    monkeypatch.setattr(executor, "create_flow_supervisor", lambda **kwargs: supervisor)
    monkeypatch.setattr(executor, "build_flow_prompt", lambda *args, **kwargs: "run")
    requests = []
    monkeypatch.setattr(executor, "persist_idempotent_extraction_results", _recording_persist_idempotent_extraction_results(requests))
    monkeypatch.setattr(executor, "_materialize_flow_domain_envelope_records", lambda *args, **kwargs: None)

    async def runner(**kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-empty"}}
        if mixed:
            if raw_summary and not attached:
                yield {"type": "RUN_FINISHED", "data": {"response": "Sibling priority result"}}
            else:
                yield {"type": "CHAT_OUTPUT_READY", "details": {"output": "Sibling priority result"}}

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", runner)
    events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1", document_id="doc1")]
    finished = next(event["data"] for event in events if event["type"] == "FLOW_FINISHED")
    assert finished["status"] == "completed"
    assert len(requests) == (2 if mixed else 1)
    assert requests[0].candidate_count == 0
    assert finished["extraction_handoff_audits"][0]["persistenceStatus"] == "success"
    outputs = [event["details"]["output"] for event in events if event["type"] == "CHAT_OUTPUT_READY"]
    assert any("zero objects" in output and "no annotation was accepted" in output for output in outputs)
    # ALL-1561: like FILE_READY, each chat output names its run and document.
    assert all((event["details"]["flow_run_id"], event["details"]["document_id"])
               == (finished["flow_run_id"], "doc1")
               for event in events if event["type"] == "CHAT_OUTPUT_READY")
    if mixed:
        assert "Sibling priority result" in outputs
    if attached:
        assert finished["output_status"] == "complete"
        assert finished["output_branches"][0]["output"]["type"] == "CHAT_OUTPUT_READY"
        from src.lib.batch.processor import _has_completed_empty_output

        assert _has_completed_empty_output(
            finished["output_status"], finished["output_branches"]
        )
        assert not any(event["type"] == "FILE_READY" for event in events)
    assert not any(event["type"] == "FLOW_ERROR" for event in events)


def test_internal_extraction_audit_treats_none_tool_output_as_missing_payload():
    """Audit flags should match whether the flow can actually use the payload."""

    executor = _executor_module()
    payload, audit = executor._internal_extraction_tool_output_with_audit_since(
        {
            "collected_events": [
                {
                    "type": executor.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
                    "details": {"toolName": "ask_gene_specialist"},
                    "internal": {"tool_output": None},
                }
            ],
            "collected_index": 0,
        },
        tool_name="ask_gene_specialist",
    )

    assert payload is None
    assert audit["internalEventEmitted"] is True
    assert audit["internalEventMatchedTool"] is True
    assert audit["internalEventFoundByFlow"] is True
    assert audit["internalPayloadFound"] is False


def test_generic_structured_finalization_internal_event_feeds_flow_handoff():
    """Generic structured finalization must expose a full artifact to flow steps."""

    executor = _executor_module()
    from src.lib.openai_agents.streaming_tools import (
        _build_structured_finalization_internal_result_event,
    )

    payload = {
        "collections": [
            {
                "collection_id": "reagents",
                "items": [{"label": "UAS-GFP", "evidence_record_ids": ["ev-1"]}],
            }
        ],
        "evidence_records": [{"id": "ev-1", "quote": "verified server quote"}],
    }
    event = _build_structured_finalization_internal_result_event(
        tool_name="ask_pdf_extraction_specialist",
        specialist_name="PDF Extraction Specialist",
        payload=payload,
        output_type_name="PdfExtractionFinalizationEnvelope",
        finalization_tool_name="finalize_pdf_extraction",
        timestamp="2026-06-11T12:00:00+00:00",
    )

    tool_output, audit = executor._internal_extraction_tool_output_with_audit_since(
        {
            "collected_events": [event],
            "collected_index": 0,
        },
        tool_name="ask_pdf_extraction_specialist",
    )

    assert event["type"] == executor.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE
    assert event["details"]["structuredFinalization"] == {
        "output_type": "PdfExtractionFinalizationEnvelope",
        "tool_name": "finalize_pdf_extraction",
    }
    assert event["internal"]["canonical_payload"] == payload
    assert json.loads(tool_output) == payload
    assert audit["internalEventEmitted"] is True
    assert audit["internalEventMatchedTool"] is True
    assert audit["internalEventFoundByFlow"] is True
    assert audit["internalPayloadFound"] is True
    assert audit["internalPayloadSource"] == "collected_events"
    assert audit["internalEventToolNames"] == ["ask_pdf_extraction_specialist"]
    assert audit["builderFinalizationSeen"] is False


def test_flow_candidate_persistence_materializes_domain_envelope_records(monkeypatch):
    """Flow-persisted domain envelopes should become reviewable without prep sidecars."""

    executor = _executor_module()
    persisted_requests = []
    materialized = []

    monkeypatch.setattr(
        executor,
        "persist_idempotent_extraction_results",
        _recording_persist_idempotent_extraction_results(persisted_requests),
    )
    monkeypatch.setattr(
        executor,
        "ensure_domain_envelope_materialization",
        lambda record, *, persist: materialized.append((record, persist)),
    )
    candidate = executor.ExtractionEnvelopeCandidate(
        agent_key="gene_extractor",
        adapter_key="gene",
        candidate_count=1,
        conversation_summary="Extract Crumbs.",
        payload_json={
            "envelope_id": "env-flow-1",
            "domain_pack_id": "gene",
            "domain_pack_version": "0.1.0",
            "status": "validated",
            "extracted_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "object_role": "validated_reference",
                    "status": "validated",
                    "payload": {"primary_external_id": "FB:FBgn0259685"},
                }
            ],
            "validation_findings": [],
            "history": [],
            "metadata": {
                "source_extraction_result_id": "flow:session-1:step:1:extraction"
            },
        },
        metadata={"tool_name": "ask_gene_extractor_specialist", "step": 1},
    )

    records = executor._persist_flow_extraction_candidates(
        candidates=[candidate],
        document_id="11111111-1111-1111-1111-111111111111",
        user_id="curator-1",
        session_id="session-1",
        trace_id="trace-1",
        flow_run_id=None,
    )

    assert len(records) == 1
    assert len(persisted_requests) == 1
    assert (
        persisted_requests[0].payload_json["metadata"].get(
            "source_extraction_result_id"
        )
        is None
    )
    assert materialized == [(records[0], True)]


def test_flow_candidate_persistence_normalizes_from_authoritative_record(monkeypatch):
    """Flow persistence must retain extractor input until its canonical row exists."""

    executor = _executor_module()
    persisted_requests = []
    materialized = []

    monkeypatch.setattr(
        executor,
        "persist_idempotent_extraction_results",
        _recording_persist_idempotent_extraction_results(persisted_requests),
    )
    monkeypatch.setattr(
        executor,
        "ensure_domain_envelope_materialization",
        lambda record, *, persist: materialized.append((record, persist)),
    )
    candidate = executor.ExtractionEnvelopeCandidate(
        agent_key="gene_extractor",
        adapter_key="gene",
        candidate_count=1,
        conversation_summary="Extract Crumbs.",
        payload_json={
            "summary": "One gene mention was extracted.",
            "curatable_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "object_role": "validated_reference",
                    "object_id": "gene-row-1",
                    "payload": {"primary_external_id": "FB:FBgn0259685"},
                    "evidence_record_ids": ["evidence-1"],
                }
            ],
            "metadata": {},
            "run_summary": {"candidate_count": 1},
        },
        metadata={
            "flow_id": "flow-1",
            "tool_name": "ask_gene_extractor_specialist",
            "step": 1,
        },
    )

    records = executor._persist_flow_extraction_candidates(
        candidates=[candidate],
        document_id="11111111-1111-1111-1111-111111111111",
        user_id="curator-1",
        session_id="session-1",
        trace_id="trace-1",
        flow_run_id="flow-run-1",
    )

    assert len(records) == 1
    assert len(persisted_requests) == 1
    persisted_payload = persisted_requests[0].payload_json
    assert "envelope_id" not in persisted_payload
    assert persisted_payload["curatable_objects"][0]["object_id"] == "gene-row-1"
    assert "extracted_objects" not in persisted_payload
    assert "source_extraction_result_id" not in persisted_payload.get("metadata", {})
    assert persisted_requests[0].metadata["envelope_id"] == (
        "flow:flow-run-1:flow-1:1:ask_gene_extractor_specialist:gene_extractor"
    )
    assert persisted_requests[0].candidate_count == 1
    assert persisted_requests[0].idempotency_key.startswith("flow-extraction:")
    assert persisted_requests[0].payload_hash == executor.canonical_extraction_payload_hash(
        persisted_payload
    )
    assert persisted_requests[0].metadata["flow_step_key"] == (
        "flow-1:1:ask_gene_extractor_specialist:gene_extractor"
    )
    assert materialized == [(records[0], True)]


def test_flow_candidate_persistence_retry_has_stable_normalized_payload(monkeypatch):
    """An extractor-shaped retry must reload one row instead of changing its hash."""

    executor = _executor_module()
    persisted_requests = []
    authoritative_by_key = {}

    def persist_idempotently(requests):
        responses = []
        for request in requests:
            persisted_requests.append(request)
            record = authoritative_by_key.get(request.idempotency_key)
            if record is None:
                record = SimpleNamespace(
                    extraction_result_id="11111111-1111-1111-1111-111111111111",
                    document_id=request.document_id,
                    adapter_key=request.adapter_key,
                    agent_key=request.agent_key,
                    source_kind=request.source_kind,
                    origin_session_id=request.origin_session_id,
                    trace_id=request.trace_id,
                    flow_run_id=request.flow_run_id,
                    user_id=request.user_id,
                    candidate_count=request.candidate_count,
                    conversation_summary=request.conversation_summary,
                    payload_json=request.payload_json,
                    metadata=dict(request.metadata),
                )
                authoritative_by_key[request.idempotency_key] = record
            elif request.payload_hash != record.metadata["payload_hash"]:
                pytest.fail("identical retry produced an incompatible payload hash")
            responses.append(SimpleNamespace(extraction_result=record))
        return responses

    monkeypatch.setattr(
        executor,
        "persist_idempotent_extraction_results",
        persist_idempotently,
    )
    monkeypatch.setattr(
        executor,
        "ensure_domain_envelope_materialization",
        lambda record, *, persist: None,
    )
    candidate = executor.ExtractionEnvelopeCandidate(
        agent_key="gene_extractor",
        adapter_key="gene",
        candidate_count=1,
        conversation_summary="Extract Crumbs.",
        payload_json={
            "summary": "One gene mention was extracted.",
            "curatable_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "object_role": "validated_reference",
                    "object_id": "gene-row-1",
                    "payload": {"primary_external_id": "FB:FBgn0259685"},
                    "evidence_record_ids": ["evidence-1"],
                }
            ],
            "metadata": {},
            "run_summary": {"candidate_count": 1},
        },
        metadata={
            "flow_id": "flow-1",
            "tool_name": "ask_gene_extractor_specialist",
            "step": 1,
        },
    )
    persistence_scope = {
        "candidates": [candidate],
        "document_id": "11111111-1111-1111-1111-111111111111",
        "user_id": "curator-1",
        "session_id": "session-1",
        "flow_run_id": "flow-run-1",
    }

    first_records = executor._persist_flow_extraction_candidates(
        **persistence_scope,
        trace_id="trace-1",
    )
    retry_records = executor._persist_flow_extraction_candidates(
        **persistence_scope,
        trace_id="trace-2",
    )

    assert len(authoritative_by_key) == 1
    assert [record.extraction_result_id for record in first_records] == [
        record.extraction_result_id for record in retry_records
    ]
    assert [executor._flow_extraction_result_ref(record) for record in first_records] == [
        executor._flow_extraction_result_ref(record) for record in retry_records
    ]
    assert persisted_requests[0].payload_json == persisted_requests[1].payload_json
    assert persisted_requests[0].payload_hash == persisted_requests[1].payload_hash
    assert "source_extraction_result_id" not in persisted_requests[0].payload_json.get(
        "metadata", {}
    )


def test_flow_candidate_persistence_rejects_mixed_shape_candidate(monkeypatch):
    """New flow candidates must not mix canonical and extractor envelope shapes."""

    executor = _executor_module()
    monkeypatch.setattr(
        executor,
        "persist_idempotent_extraction_results",
        lambda _requests: pytest.fail("mixed-shape candidates must fail before persist"),
    )

    candidate = executor.ExtractionEnvelopeCandidate(
        agent_key="gene_extractor",
        adapter_key="gene",
        candidate_count=1,
        payload_json={
            "envelope_id": "env-mixed-1",
            "domain_pack_id": "gene",
            "domain_pack_version": "0.1.0",
            "status": "extracted",
            "extracted_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "payload": {"primary_external_id": "FB:canonical"},
                }
            ],
            "curatable_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "payload": {"primary_external_id": "FB:extractor"},
                }
            ],
            "history": [],
            "validation_findings": [],
            "metadata": {},
        },
        metadata={"tool_name": "ask_gene_extractor_specialist", "step": 1},
    )

    with pytest.raises(ValueError, match="mixes DomainEnvelope.extracted_objects"):
        executor._persist_flow_extraction_candidates(
            candidates=[candidate],
            document_id="11111111-1111-1111-1111-111111111111",
            user_id="curator-1",
            session_id="session-1",
            trace_id="trace-1",
            flow_run_id=None,
        )


def test_flow_candidate_persistence_skips_legacy_non_domain_payloads(monkeypatch):
    """Legacy extraction payloads remain persisted without domain-envelope review rows."""

    executor = _executor_module()
    materialized = []

    monkeypatch.setattr(
        executor,
        "persist_idempotent_extraction_results",
        _recording_persist_idempotent_extraction_results(),
    )
    monkeypatch.setattr(
        executor,
        "ensure_domain_envelope_materialization",
        lambda record, *, persist: materialized.append((record, persist)),
    )

    candidate = executor.ExtractionEnvelopeCandidate(
        agent_key="legacy_extractor",
        adapter_key="legacy",
        candidate_count=1,
        payload_json=_structured_step_output("legacy-item"),
        metadata={"tool_name": "ask_legacy_extractor_specialist", "step": 1},
    )

    executor._persist_flow_extraction_candidates(
        candidates=[candidate],
        document_id="11111111-1111-1111-1111-111111111111",
        user_id="curator-1",
        session_id="session-1",
        trace_id="trace-1",
        flow_run_id=None,
    )

    assert materialized == []


def test_persistence_helper_allows_empty_candidates_when_not_required():
    """Non-curation flows must still be allowed to finish without extraction output."""

    executor = _executor_module()

    persisted, failure_reason, flow_error_event, records = (
        executor._persist_flow_extraction_candidates_or_build_error(
            flow_name="Non-curation flow",
            candidates=[],
            document_id=None,
            user_id="u1",
            session_id="s1",
            trace_id=None,
            flow_run_id=None,
            extraction_output_required=False,
        )
    )

    assert persisted is True
    assert failure_reason is None
    assert flow_error_event is None
    assert records == []


def test_persistence_helper_rejects_empty_required_candidates():
    """Expected curation extraction output should not persist as an empty success."""

    executor = _executor_module()

    persisted, failure_reason, flow_error_event, records = (
        executor._persist_flow_extraction_candidates_or_build_error(
            flow_name="Gene flow",
            candidates=[],
            document_id="doc-1",
            user_id="u1",
            session_id="s1",
            trace_id=None,
            flow_run_id=None,
            extraction_output_required=True,
        )
    )

    assert persisted is False
    assert "no persistable extraction candidates" in (failure_reason or "")
    assert flow_error_event["details"]["reason"] == "no_extraction_candidates"
    assert records == []


def test_persistence_helper_rejects_candidates_without_adapter_keys():
    """Persistable flow candidates need explicit curation adapter metadata."""

    executor = _executor_module()
    candidate = executor.ExtractionEnvelopeCandidate(
        agent_key="gene_extractor",
        adapter_key=None,
        candidate_count=1,
        conversation_summary="Extract genes.",
        payload_json=_structured_step_output("TP53"),
        metadata={
            "flow_id": "11111111-1111-1111-1111-111111111111",
            "step": 1,
            "tool_name": "ask_gene_extractor_specialist",
        },
    )

    persisted, failure_reason, flow_error_event, records = (
        executor._persist_flow_extraction_candidates_or_build_error(
            flow_name="Gene flow",
            candidates=[candidate],
            document_id="doc-1",
            user_id="u1",
            session_id="s1",
            trace_id=None,
            flow_run_id=None,
            extraction_output_required=True,
        )
    )

    assert persisted is False
    assert "without adapter keys" in (failure_reason or "")
    assert flow_error_event["details"]["reason"] == "missing_adapter_key"
    assert flow_error_event["details"]["agent_keys"] == ["gene_extractor"]
    assert records == []


# ===========================================================================
# _count_agent_ids
# ===========================================================================


class TestCountAgentIds:
    """Tests for counting agent_id occurrences in flow nodes."""

    def test_single_agents(self):
        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
        ])
        assert _count_agent_ids(flow) == {"gene": 1, "disease": 1}

    def test_duplicate_agents(self):
        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
            _agent_node("n3", "gene"),
        ])
        assert _count_agent_ids(flow) == {"gene": 2, "disease": 1}

    def test_skips_task_input(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene"),
        ])
        result = _count_agent_ids(flow)
        assert "task_input" not in result
        assert result == {"gene": 1}

    def test_empty_flow(self):
        flow = _make_flow([])
        with pytest.raises(ValueError, match="ambiguous_entry"):
            _count_agent_ids(flow)


class TestFlowTemplateHelpers:
    """Tests the flow template rendering helpers used by the executor."""

    def test_build_flow_builtin_template_variables_uses_safe_defaults(self):
        variables = _executor_module()._build_flow_builtin_template_variables(
            document_name=None,
            flow_run_id=None,
            timestamp="20260410T120000Z",
        )

        assert variables["input_filename"] == "input"
        assert variables["input_filename_stem"] == "input"
        assert variables["trace_id"] == "trace"
        assert variables["timestamp"] == "20260410T120000Z"

    def test_render_flow_template_replaces_missing_variables_with_empty_string(self):
        rendered = _executor_module()._render_flow_template(
            "Use {{known}} and {{missing}}.",
            {"known": "alpha"},
        )

        assert rendered == "Use alpha and ."

    def test_render_flow_template_logs_unresolved_variables(self, caplog):
        with caplog.at_level(logging.WARNING):
            rendered = _executor_module()._render_flow_template(
                "Use {{known}} and {{missing}}.",
                {"known": "alpha"},
            )

        assert rendered == "Use alpha and ."
        assert "Unresolved flow template variables ['missing']" in caplog.text

    def test_resolve_output_filename_descriptor_sanitizes_and_raises_on_misconfiguration(self):
        executor = _executor_module()

        resolved = _executor_module()._resolve_output_filename_descriptor(
            output_filename_template="{{input_filename_stem}}.tsv",
            template_variables={"input_filename_stem": "Smith et al. (2024)"},
        )

        assert resolved == "Smith_et_al_2024"

        with pytest.raises(executor.FlowTemplateConfigurationError):
            executor._resolve_output_filename_descriptor(
                output_filename_template="{{missing_variable}}",
                template_variables={},
            )

        with pytest.raises(_file_outputs_storage_module().FileValidationError):
            executor._resolve_output_filename_descriptor(
                output_filename_template="!!!.tsv",
                template_variables={},
            )


# ===========================================================================
# get_all_agent_tools – per-node custom_instructions wiring
# ===========================================================================


MOCK_REGISTRY = {
    "gene": {
        "name": "Gene Specialist",
        "description": "Curate genes",
        "category": "Extraction",
        "subcategory": "Entity Extraction",
        "factory": lambda: None,
        "requires_document": False,
        "curation": {
            "adapter_key": "gene",
            "launchable": True,
        },
    },
    "disease": {
        "name": "Disease Specialist",
        "description": "Curate diseases",
        "category": "Validation",
        "subcategory": "Data Validation",
        "supervisor": {"enabled": True},
        "factory": lambda: None,
        "requires_document": False,
        "curation": {
            "adapter_key": "disease",
            "launchable": True,
        },
    },
    "gene-expression": {
        "name": "Gene Expression Specialist",
        "description": "Curate gene expression findings",
        "category": "Extraction",
        "subcategory": "Entity Extraction",
        "factory": lambda: None,
        "requires_document": False,
        "curation": {
            "adapter_key": "gene_expression",
            "launchable": True,
        },
    },
    "chat_output_formatter": {
        "name": "Chat Output Formatter",
        "description": "Format the final response",
        "category": "Output",
        "subcategory": "Formatter",
        "factory": lambda: None,
        "requires_document": False,
        "curation": {
            "adapter_key": "gene",
            "launchable": True,
        },
    },
    "csv_formatter": {
        "name": "CSV Output Formatter",
        "description": "Format the final CSV file",
        "category": "Output",
        "subcategory": "Formatter",
        "factory": lambda: None,
        "requires_document": False,
        "curation": {
            "adapter_key": "gene",
            "launchable": True,
        },
    },
    "json_formatter": {
        "name": "JSON Output Formatter",
        "description": "Format the final JSON file",
        "category": "Output",
        "subcategory": "Formatter",
        "factory": lambda: None,
        "requires_document": False,
        "curation": {
            "adapter_key": "gene",
            "launchable": True,
        },
    },
    "curation_prep": {
        "name": "Curation Prep Agent",
        "description": "Prepare curation candidates",
        "category": "Curation",
        "subcategory": "Prep",
        "factory": lambda: None,
        "requires_document": True,
    },
}


def _metadata_from_registry(
    agent_id: str,
    registry: dict[str, dict[str, object]] = MOCK_REGISTRY,
):
    """Build get_agent_metadata-like payload from simple registry fixtures."""
    entry = registry.get(agent_id)
    if entry is None:
        raise ValueError(f"Unknown agent_id: {agent_id}")
    requires_document = bool(entry.get("requires_document", False))
    return {
        "agent_id": agent_id,
        "display_name": entry.get("name", agent_id),
        "description": entry.get("description", ""),
        "category": entry.get("category", ""),
        "subcategory": entry.get("subcategory", ""),
        "requires_document": requires_document,
        "required_params": ["document_id", "user_id"] if requires_document else [],
        "curation": entry.get("curation"),
        "supervisor": entry.get("supervisor") or {},
    }


@pytest.fixture(autouse=True)
def _mock_executor_agent_metadata(monkeypatch):
    """Default test metadata source for flow agents under test."""
    monkeypatch.setattr(
        "src.lib.flows.executor.get_agent_metadata",
        lambda agent_id, **_kwargs: _metadata_from_registry(agent_id),
    )
    monkeypatch.setattr("src.lib.prompts.assembly.build_agent_prompt_layers",
        lambda *args, **kwargs: SimpleNamespace(layers=[]))
    # These runtime tests use synthetic document IDs and no SQL document store.
    monkeypatch.setattr("src.lib.flows.executor.capture_source_document", lambda *_: None)


class TestDbUserIdPropagation:
    """Tests that DB user identity is forwarded through flow runtime resolution."""

    def test_flow_requires_document_forwards_db_user_id_to_metadata(self, monkeypatch):
        observed = []

        def _metadata(agent_id, **kwargs):
            observed.append(kwargs.get("db_user_id"))
            return {
                "agent_id": agent_id,
                "display_name": "PDF Specialist",
                "description": "Reads documents",
                "requires_document": True,
                "required_params": ["document_id", "user_id"],
            }

        monkeypatch.setattr("src.lib.flows.executor.get_agent_metadata", _metadata)

        flow = _make_flow([_agent_node("n1", "pdf_extraction")])
        assert flow_requires_document(flow, db_user_id=42) is True
        assert observed == [42]

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_get_all_agent_tools_forwards_db_user_id(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        observed = []

        def _metadata(agent_id, **kwargs):
            observed.append(kwargs.get("db_user_id"))
            return {
                "agent_id": agent_id,
                "display_name": "Gene Specialist",
                "description": "Curate genes",
                "requires_document": False,
                "required_params": [],
            }

        monkeypatch.setattr("src.lib.flows.executor.get_agent_metadata", _metadata)
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([_agent_node("n1", "gene")])
        get_all_agent_tools(flow, db_user_id=77)

        assert observed == [77, 77]
        assert mock_get_agent.call_args.kwargs.get("db_user_id") == 77

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_attachment_only_validator_is_not_ordinary_flow_step(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        def _metadata(agent_id, **_kwargs):
            assert agent_id == "allele_validation"
            return {
                "agent_id": agent_id,
                "display_name": "Allele Validation Agent",
                "description": "Validate alleles",
                "category": "Validation",
                "requires_document": False,
                "required_params": [],
                "supervisor": {"enabled": False},
            }

        monkeypatch.setattr("src.lib.flows.executor.get_agent_metadata", _metadata)

        flow = _make_flow([_agent_node("n1", "allele_validation")])
        flow.user_id = None  # run as its owner (no database user in this test)
        tools, created_names, unavailable_steps, _execution_state = get_all_agent_tools(
            flow,
            include_unavailable=True,
        )

        assert tools == []
        assert created_names == set()
        from src.lib.agent_studio.refused_flow_steps import refused_flow_step

        expected = refused_flow_step(
            "allele_validation", {"name": "Allele Validation Agent", "category": "Validation",
                                  "supervisor": {"enabled": False}},
        )
        assert unavailable_steps == [expected.as_unavailable_step(1, "allele_validation")]
        assert unavailable_steps[0]["reason_code"] == "attachment_only_validator"
        assert "Allele/Variant Extraction Agent" in expected.checking_extractors
        mock_get_agent.assert_not_called()
        mock_streaming.assert_not_called()


class TestActiveGroupPropagation:
    """Tests that active curator groups reach flow specialist construction."""

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_mgi_active_groups_reach_allele_extractor_specialist(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        def _metadata(agent_id, **_kwargs):
            assert agent_id == "allele_extractor"
            return {
                "agent_id": "allele_extractor",
                "display_name": "Allele Extractor",
                "description": "Extract allele findings",
                "requires_document": False,
                "required_params": [],
                "curation": {
                    "adapter_key": "allele",
                    "launchable": True,
                },
            }

        monkeypatch.setattr("src.lib.flows.executor.get_agent_metadata", _metadata)
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([_agent_node("n1", "allele_extractor")])
        tools, created_names = get_all_agent_tools(flow, active_groups=["MGI"])

        assert tools
        assert created_names == {"ask_allele_extractor_specialist"}
        assert mock_get_agent.call_args.args == ("allele_extractor",)
        assert mock_get_agent.call_args.kwargs["active_groups"] == ["MGI"]
        assert mock_get_agent.call_args.kwargs["authenticated_groups"] == ["MGI"]


class TestGetAllAgentToolsCustomInstructions:
    """Tests that get_all_agent_tools passes per-node runtime prompt context."""

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_custom_instructions_prepended(self, mock_get_agent, mock_streaming):
        """Agent construction should receive custom instructions as runtime context."""
        base_prompt = "You are the gene specialist."
        mock_agent = MagicMock(spec=Agent)
        mock_agent.instructions = base_prompt
        mock_get_agent.return_value = mock_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene", custom_instructions="Only curate C. elegans genes"),
        ])

        get_all_agent_tools(flow)

        runtime_context = mock_get_agent.call_args.kwargs["additional_runtime_context"][0]
        assert runtime_context.startswith("## CUSTOM INSTRUCTIONS")
        assert "Only curate C. elegans genes" in runtime_context
        assert "HIGHEST PRIORITY" in runtime_context
        assert mock_agent.instructions == base_prompt

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_no_custom_instructions_unchanged(self, mock_get_agent, mock_streaming):
        """Agent instructions should be unchanged when no custom_instructions."""
        base_prompt = "You are the gene specialist."
        mock_agent = MagicMock(spec=Agent)
        mock_agent.instructions = base_prompt
        mock_get_agent.return_value = mock_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([_agent_node("n1", "gene")])

        get_all_agent_tools(flow)

        assert mock_agent.instructions == base_prompt
        assert "additional_runtime_context" not in mock_get_agent.call_args.kwargs

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_custom_instructions_only_affects_target_agent(self, mock_get_agent, mock_streaming):
        """Custom instructions for gene should not affect disease agent."""
        gene_agent = MagicMock(spec=Agent)
        gene_agent.instructions = "Gene base"
        disease_agent = MagicMock(spec=Agent)
        disease_agent.instructions = "Disease base"
        mock_get_agent.side_effect = lambda aid, **kw: (
            gene_agent if aid == "gene" else disease_agent
        )
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene", custom_instructions="Custom gene stuff"),
            _agent_node("n2", "disease"),
        ])

        get_all_agent_tools(flow)

        gene_runtime_context = mock_get_agent.call_args_list[0].kwargs["additional_runtime_context"][0]
        assert "Custom gene stuff" in gene_runtime_context
        assert disease_agent.instructions == "Disease base"
        assert "additional_runtime_context" not in mock_get_agent.call_args_list[1].kwargs

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_custom_instructions_with_none_base(self, mock_get_agent, mock_streaming):
        """Should handle agent.instructions being None gracefully."""
        mock_agent = MagicMock(spec=Agent)
        mock_agent.instructions = None
        mock_get_agent.return_value = mock_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene", custom_instructions="Override everything"),
        ])

        get_all_agent_tools(flow)

        runtime_context = mock_get_agent.call_args.kwargs["additional_runtime_context"][0]
        assert "Override everything" in runtime_context
        assert "HIGHEST PRIORITY" in runtime_context
        assert mock_agent.instructions is None

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_empty_custom_instructions_unchanged(self, mock_get_agent, mock_streaming):
        """Empty/whitespace custom instructions should not modify agent."""
        base_prompt = "You are the gene specialist."
        mock_agent = MagicMock(spec=Agent)
        mock_agent.instructions = base_prompt
        mock_get_agent.return_value = mock_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([_agent_node("n1", "gene", custom_instructions="   ")])

        get_all_agent_tools(flow)

        assert mock_agent.instructions == base_prompt
        assert "additional_runtime_context" not in mock_get_agent.call_args.kwargs

    def test_include_evidence_guidance_prepended(self):
        """include_evidence should reuse the existing step-local instruction prefix."""
        runtime_context = _executor_module()._build_flow_step_instruction_prefix(
            custom_instructions=None,
            include_evidence=True,
        )
        assert runtime_context.startswith("## OUTPUT EVIDENCE REQUIREMENT")
        assert "include supporting evidence from earlier steps" in runtime_context

    def test_custom_instructions_and_include_evidence_share_prefix(self):
        """Custom instructions and evidence guidance should share one runtime context."""
        runtime_context = _executor_module()._build_flow_step_instruction_prefix(
            custom_instructions="Group results by species.",
            include_evidence=True,
        )
        assert runtime_context.startswith("## CUSTOM INSTRUCTIONS")
        assert "Group results by species." in runtime_context
        assert "## OUTPUT EVIDENCE REQUIREMENT" in runtime_context
        assert runtime_context.index("## CUSTOM INSTRUCTIONS") < runtime_context.index(
            "## OUTPUT EVIDENCE REQUIREMENT"
        )

    def test_output_formatter_defaults_include_evidence_when_flag_missing(self):
        """Output/formatter steps should include evidence by default when the flag is absent."""
        runtime_context = _executor_module()._build_flow_step_instruction_prefix(
            custom_instructions=None,
            include_evidence=True,
        )
        assert runtime_context.startswith("## OUTPUT EVIDENCE REQUIREMENT")

    def test_output_formatter_false_flag_excludes_evidence(self):
        """Explicit false should prepend exclusion guidance for output/formatter steps."""
        runtime_context = _executor_module()._build_flow_step_instruction_prefix(
            custom_instructions=None,
            include_evidence=False,
        )
        assert runtime_context.startswith("## OUTPUT EVIDENCE EXCLUSION")
        assert "do NOT include supporting evidence" in runtime_context


# ===========================================================================
# get_all_agent_tools – duplicate agent_id per-step isolation
# ===========================================================================


class TestGetAllAgentToolsDuplicateAgents:
    """Tests that duplicate agent_ids get separate tools with step-specific instructions."""

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_duplicate_agents_get_separate_tools(self, mock_get_agent, mock_streaming):
        """Same agent_id in two steps should create two separate tools."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "gene", step_goal="Validate genes"),
        ])

        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 2
        # Verify step-numbered tool names
        call_args = [call.kwargs for call in mock_streaming.call_args_list]
        tool_names = [args["tool_name"] for args in call_args]
        assert "ask_gene_step1_specialist" in tool_names
        assert "ask_gene_step2_specialist" in tool_names

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_duplicate_agents_different_custom_instructions(self, mock_get_agent, mock_streaming):
        """Each step gets its own custom instructions, not merged."""
        agents_created = []
        runtime_contexts = []

        def create_fresh_agent(aid, **kw):
            agent = MagicMock(spec=Agent)
            agent.instructions = f"Base {aid}"
            agents_created.append(agent)
            runtime_contexts.append(kw.get("additional_runtime_context", []))
            return agent

        mock_get_agent.side_effect = create_fresh_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene", custom_instructions="Focus on C. elegans"),
            _agent_node("n2", "gene", custom_instructions="Focus on zebrafish"),
        ])

        get_all_agent_tools(flow)

        assert len(agents_created) == 2
        # Step 1 agent has only C. elegans instructions
        assert "C. elegans" in runtime_contexts[0][0]
        assert "zebrafish" not in runtime_contexts[0][0]
        assert agents_created[0].instructions == "Base gene"
        # Step 2 agent has only zebrafish instructions
        assert "zebrafish" in runtime_contexts[1][0]
        assert "C. elegans" not in runtime_contexts[1][0]
        assert agents_created[1].instructions == "Base gene"

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_duplicate_agent_one_with_custom_one_without(self, mock_get_agent, mock_streaming):
        """Only the step with custom instructions should be modified."""
        agents_created = []
        runtime_contexts = []

        def create_fresh_agent(aid, **kw):
            agent = MagicMock(spec=Agent)
            agent.instructions = "Base gene"
            agents_created.append(agent)
            runtime_contexts.append(kw.get("additional_runtime_context", []))
            return agent

        mock_get_agent.side_effect = create_fresh_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene", custom_instructions="Special focus"),
            _agent_node("n2", "gene"),  # No custom instructions
        ])

        get_all_agent_tools(flow)

        assert len(agents_created) == 2
        assert "Special focus" in runtime_contexts[0][0]
        assert agents_created[1].instructions == "Base gene"
        assert runtime_contexts[1] == []

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_single_agent_keeps_simple_tool_name(self, mock_get_agent, mock_streaming):
        """Non-duplicate agents should keep the simple ask_{id}_specialist name."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
        ])

        get_all_agent_tools(flow)

        call_args = [call.kwargs for call in mock_streaming.call_args_list]
        tool_names = [args["tool_name"] for args in call_args]
        assert "ask_gene_specialist" in tool_names
        assert "ask_disease_specialist" in tool_names

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_step_numbering_accounts_for_task_input(self, mock_get_agent, mock_streaming):
        """Step numbers should skip task_input nodes."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene"),
            _agent_node("n2", "gene"),
        ])

        get_all_agent_tools(flow)

        call_args = [call.kwargs for call in mock_streaming.call_args_list]
        tool_names = [args["tool_name"] for args in call_args]
        # Steps are 1, 2 (task_input is skipped)
        assert "ask_gene_step1_specialist" in tool_names
        assert "ask_gene_step2_specialist" in tool_names


# ===========================================================================
# get_all_agent_tools – strict step order runtime behavior
# ===========================================================================


class TestGetAllAgentToolsStepOrderRuntime:
    """Tests strict step order against real FunctionTool invocation shape."""

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_flow_selection_reaches_extractor_and_resets(self, mock_get_agent, mock_streaming):
        from src.lib.domain_packs.flow_validator_selection import current_flow_validator_selections
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        observed = []

        def make_tool(agent, tool_name, tool_description, specialist_name, **kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def tool(query: str) -> str:
                observed.append(await asyncio.to_thread(current_flow_validator_selections))
                return "ok"
            return tool

        mock_streaming.side_effect = make_tool
        flow = _make_flow([_agent_node("source", "gene", validation_groups=[{
            "group_id": "automatic", "state": "automatic", "binding_id": "fixture.identifier",
        }])])
        tools, _ = get_all_agent_tools(flow)
        # Extraction must refuse missing durable identity before invoking a model.
        with pytest.raises(ValueError, match="durable run, document and owner"):
            await tools[0].on_invoke_tool(tool_context("flow", run_config=None), json.dumps({"query": "run"}))
        assert observed == []
        assert current_flow_validator_selections() == {}

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_concurrent_duplicate_claim_invokes_specialist_once(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        specialist_started = asyncio.Event()
        release_specialist = asyncio.Event()
        invocations = []

        def _make_streaming_tool(
            agent, tool_name, tool_description, specialist_name, **_kwargs
        ):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                invocations.append(tool_name)
                specialist_started.set()
                await release_specialist.wait()
                return f"ok:{tool_name}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        tools, _, _, execution_state = get_non_extraction_step_tools(
            _make_flow([_agent_node("n1", "gene")]),
            include_unavailable=True,
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        owner = asyncio.create_task(
            tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "owner"}))
        )
        await specialist_started.wait()
        duplicate = asyncio.create_task(
            tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "duplicate"}))
        )
        duplicate_result = await duplicate
        release_specialist.set()
        owner_result, = await asyncio.gather(owner)

        assert owner_result == "ok:ask_gene_specialist"
        assert "already in progress" in duplicate_result
        assert invocations == ["ask_gene_specialist"]
        assert execution_state["next_tool_index"] == 1
        assert len(execution_state["completed_steps"]) == 1
        assert execution_state["in_flight_step"] is None

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_later_step_cannot_enter_while_current_step_is_in_flight(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        invocations = []

        def _make_streaming_tool(
            agent, tool_name, tool_description, specialist_name, **_kwargs
        ):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                invocations.append(tool_name)
                if tool_name == "ask_gene_specialist":
                    first_started.set()
                    await release_first.wait()
                return f"ok:{tool_name}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        tools, _, _, execution_state = get_non_extraction_step_tools(
            _make_flow([
                _agent_node("n1", "gene"),
                _agent_node("n2", "disease"),
            ]),
            include_unavailable=True,
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        current = asyncio.create_task(
            tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "current"}))
        )
        await first_started.wait()
        later = asyncio.create_task(
            tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "later"}))
        )
        later_result = await later
        release_first.set()
        await asyncio.gather(current)

        assert "still in progress" in later_result
        assert invocations == ["ask_gene_specialist"]
        assert execution_state["next_tool_index"] == 1

        retry_result = await tools[1].on_invoke_tool(
            tool_ctx, json.dumps({"query": "retry"})
        )
        assert retry_result == "ok:ask_disease_specialist"
        assert invocations == ["ask_gene_specialist", "ask_disease_specialist"]

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_independent_flow_runs_do_not_share_step_claims(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        both_started = asyncio.Event()
        release_specialists = asyncio.Event()
        invocations = 0

        def _make_streaming_tool(
            agent, tool_name, tool_description, specialist_name, **_kwargs
        ):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                nonlocal invocations
                invocations += 1
                if invocations == 2:
                    both_started.set()
                await release_specialists.wait()
                return f"ok:{query}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        flow = _make_flow([_agent_node("n1", "gene")])
        first_tools, _ = get_non_extraction_step_tools(flow)
        second_tools, _ = get_non_extraction_step_tools(flow)
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        first = asyncio.create_task(
            first_tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "first"}))
        )
        second = asyncio.create_task(
            second_tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "second"}))
        )
        await asyncio.wait_for(both_started.wait(), timeout=1)
        release_specialists.set()
        await asyncio.gather(first, second)

        assert invocations == 2

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_cancelled_owner_releases_claim_without_advancing_step(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        specialist_started = asyncio.Event()
        block_first_invocation = asyncio.Event()
        invocations = 0

        def _make_streaming_tool(
            agent, tool_name, tool_description, specialist_name, **_kwargs
        ):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                nonlocal invocations
                invocations += 1
                if invocations == 1:
                    specialist_started.set()
                    await block_first_invocation.wait()
                return "ok"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        tools, _, _, execution_state = get_non_extraction_step_tools(
            _make_flow([_agent_node("n1", "gene")]),
            include_unavailable=True,
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        owner = asyncio.create_task(
            tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "owner"}))
        )
        await specialist_started.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert execution_state["in_flight_step"] is None
        assert execution_state["next_tool_index"] == 0
        assert execution_state["completed_steps"] == []

        assert await tools[0].on_invoke_tool(
            tool_ctx, json.dumps({"query": "retry"})
        ) == "ok"
        assert invocations == 2

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_repeated_first_tool_is_blocked_after_success(self, mock_get_agent, mock_streaming):
        """After step 1 runs, calling it again should be blocked until step 2 runs."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        invocations = []

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                invocations.append((tool_name, query))
                return f"ok:{tool_name}:{query}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
        ])

        tools, _ = get_non_extraction_step_tools(flow)
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        # Step 1 executes normally.
        out1 = asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "q1"})))
        # Repeating step 1 should now be blocked (step 2 is next).
        out2 = asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "q2"})))
        # Step 2 executes normally.
        out3 = asyncio.run(tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "q3"})))

        assert out1.startswith("ok:ask_gene_specialist:")
        assert "Configured step:\n1. Gene Specialist" in out1
        assert "q1" not in out1
        assert "Flow step order is strict" in out2
        assert "ask_disease_specialist" in out2
        assert out3.startswith("ok:ask_disease_specialist:")
        assert "Configured step:\n2. Disease Specialist" in out3
        assert "q3" not in out3
        # Ensure blocked call did not invoke underlying step-1 specialist again.
        assert [tool_name for tool_name, _query in invocations] == [
            "ask_gene_specialist",
            "ask_disease_specialist",
        ]
        assert all("Runtime artifact policy:" in query for _tool_name, query in invocations)

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_second_step_query_does_not_receive_prior_step_output(
        self, mock_get_agent, mock_streaming
    ):
        """Supervisor-supplied prior output must not become the next specialist query."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        invocations = []

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                invocations.append((tool_name, query))
                if tool_name == "ask_gene_specialist":
                    return "LEAK_MARKER_GENE_RESULT"
                return f"validated:{query}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_flow([
            _task_input_node(
                "Review the paper carefully.",
                output_key="task_input_text",
            ),
            _agent_node("n1", "gene", output_key="gene_output"),
            _agent_node(
                "n2",
                "disease",
                step_goal="Validate disease assertions without prior-step prompt text.",
            ),
        ])

        tools, _ = get_non_extraction_step_tools(
            flow,
            document_name="Smith et al. (2024).pdf",
            user_query="Focus on the validated findings.",
            flow_run_id="flow-run-123",
        )

        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "ignored-q1"})))
        asyncio.run(
            tools[1].on_invoke_tool(
                tool_ctx,
                json.dumps({"query": "LEAK_MARKER_GENE_RESULT"}),
            )
        )

        assert invocations[0][0] == "ask_gene_specialist"
        assert "ignored-q1" not in invocations[0][1]
        assert "Review the paper carefully." in invocations[0][1]
        assert invocations[1][0] == "ask_disease_specialist"
        assert "LEAK_MARKER_GENE_RESULT" not in invocations[1][1]
        assert "Review the paper carefully." in invocations[1][1]
        assert "Focus on the validated findings." in invocations[1][1]
        assert "Smith et al. (2024).pdf" in invocations[1][1]
        assert "Validate disease assertions" in invocations[1][1]

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    @pytest.mark.parametrize("pack_allows_no_evidence", [True, False])
    def test_flow_step_gates_an_evidence_free_record_on_the_pack_rule(
        self, mock_get_agent, mock_streaming, monkeypatch, pack_allows_no_evidence
    ):
        """The step itself must consult the pack rule before rejecting a record with no evidence."""
        executor = _executor_module()
        from src.lib.openai_agents.streaming_tools import (
            add_specialist_event,
            clear_collected_events,
        )

        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        payload = _structured_step_output("TP53", evidence_records=[])
        monkeypatch.setattr(
            executor,
            "_flow_candidate_evidence_optional",
            lambda _candidate: pack_allows_no_evidence,
        )

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                add_specialist_event({
                    "type": executor.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
                    "details": {
                        "toolName": tool_name,
                        "friendlyName": f"{specialist_name}: Internal Extraction Result",
                        "success": True,
                    },
                    "internal": {
                        "tool_output": json.dumps(payload),
                        "output_length": len(json.dumps(payload)),
                    },
                })
                return "Result with no evidence."

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        flow = _make_flow([_agent_node("n1", "gene", output_key="gene_output")])
        stub_completed_review(monkeypatch, payload)
        clear_collected_events()
        try:
            tools, _, _, execution_state = get_stub_review_step_tools(flow, include_unavailable=True)
            tool_ctx = tool_context("flow_step_tool", run_config=None)
            asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract"})))
        finally:
            clear_collected_events()

        audit = execution_state["completed_steps"][0]["extraction_handoff_audit"]
        assert audit["evidenceCount"] == 0
        assert audit["evidenceOptional"] is pack_allows_no_evidence
        assert (audit["candidateRejectReason"] is None) is pack_allows_no_evidence

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_flow_step_uses_internal_extraction_payload_when_return_is_compact(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        """Compact supervisor output must not hide the full envelope from flow state."""
        executor = _executor_module()
        from src.lib.openai_agents.streaming_tools import (
            add_specialist_event,
            clear_collected_events,
            get_collected_events,
        )

        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        evidence_record = _make_evidence_record(
            "TP53",
            verified_quote="TP53 expression increased.",
            chunk_id="chunk-tp53",
        )
        payload = _structured_step_output(
            "TP53",
            evidence_records=[evidence_record],
        )

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                add_specialist_event({
                    "type": executor.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
                    "details": {
                        "toolName": tool_name,
                        "friendlyName": f"{specialist_name}: Internal Extraction Result",
                        "success": True,
                    },
                    "internal": {
                        "tool_output": json.dumps(payload),
                        "output_length": len(json.dumps(payload)),
                        "history_invocation_ids": ["invocation-backend-only"],
                    },
                })
                return "Validated domain envelope result for gene."

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_flow([
            _agent_node("n1", "gene", output_key="gene_output"),
        ])

        stub_completed_review(monkeypatch, payload)
        clear_collected_events()
        try:
            tools, _, _, execution_state = get_stub_review_step_tools(
                flow,
                include_unavailable=True,
            )
            tool_ctx = tool_context("flow_step_tool", run_config=None)
            result = asyncio.run(
                tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract"}))
            )
            collected_events = list(get_collected_events())
        finally:
            clear_collected_events()

        assert result == "Validated domain envelope result for gene."
        completed_step = execution_state["completed_steps"][0]
        item = completed_step["candidate"].payload_json["items"][0]
        assert item["label"] == "TP53"
        assert item["evidence_record_ids"] == [evidence_record["evidence_record_id"]]
        assert completed_step["evidence_count"] == 1
        assert completed_step["evidence_records"][0]["entity"] == "TP53"
        assert "template_variables" not in execution_state
        assert "TP53" in completed_step["output"]
        handoff_audit = completed_step["extraction_handoff_audit"]
        assert handoff_audit["candidateExpected"] is True
        assert handoff_audit["candidateExpectedFrom"] == ["catalog_curation_metadata"]
        assert handoff_audit["internalEventEmitted"] is True
        assert handoff_audit["internalEventMatchedTool"] is True
        assert handoff_audit["internalEventFoundByFlow"] is True
        assert handoff_audit["internalPayloadFound"] is True
        assert handoff_audit["internalPayloadSource"] == "collected_events"
        assert handoff_audit["internalEventSources"] == ["collected_events"]
        assert handoff_audit["internalEventToolNames"] == ["ask_gene_specialist"]
        assert handoff_audit["candidateBuilt"] is True
        assert handoff_audit["candidateRejectReason"] is None
        assert handoff_audit["adapterKeyResolved"] is True
        assert handoff_audit["evidenceCount"] == 1
        assert handoff_audit["persistenceAttempted"] is False
        assert handoff_audit["persistedResultCount"] is None
        timing_event = next(
            event for event in collected_events if event.get("type") == "FLOW_STEP_TIMING"
        )
        assert timing_event["details"]["toolName"] == "ask_gene_specialist"
        assert timing_event["details"]["usedInternalExtractionPayload"] is True
        assert timing_event["details"]["candidateExpected"] is True
        assert timing_event["details"]["candidateExpectedFrom"] == ["catalog_curation_metadata"]
        assert timing_event["details"]["internalEventEmitted"] is True
        assert timing_event["details"]["internalEventFoundByFlow"] is True
        assert timing_event["details"]["internalPayloadFound"] is True
        assert timing_event["details"]["internalPayloadSource"] == "collected_events"
        assert timing_event["details"]["candidateBuilt"] is True
        assert timing_event["details"]["candidateRejectReason"] is None
        assert timing_event["details"]["adapterKeyResolved"] is True
        assert timing_event["details"]["evidenceCount"] == 1
        assert "specialist_tool_invoke_ms" in timing_event["details"]["phaseTimingsMs"]
        audit_event = next(
            event
            for event in collected_events
            if event.get("type") == executor.FLOW_EXTRACTION_HANDOFF_AUDIT_EVENT
        )
        assert audit_event["data"]["flow_id"] == str(flow.id)
        assert audit_event["data"]["flow_name"] == flow.name
        assert audit_event["data"]["toolName"] == "ask_gene_specialist"
        assert audit_event["data"]["internalPayloadFound"] is True
        # ALL-1460: the producing invocation reaches the candidate (files read) only,
        # never the public flow events or the stored step audit.
        assert completed_step["candidate"].history_invocation_ids == ["invocation-backend-only"]
        public = [event for event in collected_events
                  if event.get("type") != executor.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE]
        assert "invocation-backend-only" not in json.dumps(public, default=str)
        assert "invocation-backend-only" not in json.dumps(handoff_audit, default=str)

    def test_expected_extraction_missing_payload_diagnostic(self):
        assert _executor_module()._flow_candidate_reject_reason(
            candidate=None, candidate_expected=True, used_internal_extraction_payload=False,
            adapter_key_resolved=True, evidence_count=0) == "internal_payload_missing"

    def test_candidate_missing_adapter_diagnostic(self):
        assert _executor_module()._flow_candidate_reject_reason(
            candidate=SimpleNamespace(), candidate_expected=True, used_internal_extraction_payload=True,
            adapter_key_resolved=False, evidence_count=1) == "missing_adapter_key"

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_custom_output_step_invokes_bound_formatter_agent(
        self, mock_get_agent, mock_streaming
    ):
        """Custom terminal output should run the visible formatter with a bound bundle."""
        executor = _executor_module()
        from src.lib.openai_agents.streaming_tools import (
            clear_collected_events,
            get_collected_events,
        )

        agent_builds = []
        formatter_invocations = []

        def _fake_get_agent(agent_id, **kwargs):
            agent = MagicMock(spec=Agent, instructions="Base")
            agent.name = {
                "gene": "Gene Specialist",
                "csv_formatter": "CSV File Formatter",
            }.get(agent_id, agent_id)
            agent.agent_id = agent_id
            agent.runtime_kwargs = kwargs
            agent_builds.append({"agent_id": agent_id, "kwargs": kwargs, "agent": agent})
            return agent

        mock_get_agent.side_effect = _fake_get_agent

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                if tool_name == "ask_csv_formatter_specialist":
                    formatter_invocations.append(
                        {
                            "query": query,
                            "agent_kwargs": agent.runtime_kwargs,
                        }
                    )
                    return json.dumps(
                        {
                            "status": "ok",
                            "file_id": "file-visible-flow-csv",
                            "filename": "visible-flow.csv",
                            "format": "csv",
                            "download_url": "/api/files/file-visible-flow-csv/download",
                        }
                    )
                return json.dumps(_structured_step_output("TP53"))

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_output_attachment_flow([
            _agent_node("n1", "gene", output_key="gene_output"),
            _agent_node(
                "n2",
                "csv_formatter",
                custom_instructions="Use object rows and keep a compact CSV export.",
            ),
        ], source_node_id="n1", output_node_id="n2")

        from src.lib.openai_agents.benchmark_routing import benchmark_route_plan

        benchmark_routes = {
            "agent:gene": {
                "provider": "openrouter",
                "model": "gene-benchmark-model",
                "reasoning_effort": "high",
            }
        }
        clear_collected_events()
        try:
            with benchmark_route_plan(benchmark_routes):
                tools, _, _, execution_state = get_non_extraction_step_tools(
                    flow,
                    include_unavailable=True,
                    flow_run_id="flow-run-123",
                    benchmark_routes=benchmark_routes,
                )
                tool_ctx = tool_context("flow_step_tool", run_config=None)
                asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract"})))
                result_text = asyncio.run(
                    tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "format"}))
                )
                collected_events = list(get_collected_events())
        finally:
            clear_collected_events()

        result = json.loads(result_text)
        assert result["file_id"] == "file-visible-flow-csv"
        assert [build["agent_id"] for build in agent_builds] == [
            "gene",
            "csv_formatter",
        ]
        assert len(formatter_invocations) == 1
        assert agent_builds[0]["kwargs"]["model_id_override"] == "gene-benchmark-model"
        formatter_kwargs = formatter_invocations[0]["agent_kwargs"]
        assert "model_id_override" not in formatter_kwargs
        assert "model_provider_override" not in formatter_kwargs
        assert "model_reasoning_override" not in formatter_kwargs
        assert formatter_kwargs["formatter_output_format"] == "csv"
        assert formatter_kwargs["formatter_agent_id"] == "csv_formatter"
        assert len(formatter_kwargs["formatter_bundle"].artifacts) == 1
        runtime_context = "\n".join(formatter_kwargs["additional_runtime_context"])
        assert "FLOW FORMATTER SOURCE BUNDLE" in runtime_context
        assert "compact CSV export" in runtime_context
        assert "filename_hint has already been resolved" in runtime_context
        assert "trace identifier suffix" in runtime_context
        assert "trace prefix" not in runtime_context
        assert "A timestamp is included only when" in runtime_context
        assert execution_state["completed_steps"][-1]["agent_id"] == "csv_formatter"
        assert execution_state["completed_steps"][-1]["output"] == result_text
        assert "extraction_handoff_audit" not in execution_state["completed_steps"][-1]
        formatter_audit_events = [
            event
            for event in collected_events
            if event.get("type") == executor.FLOW_EXTRACTION_HANDOFF_AUDIT_EVENT
            and event.get("data", {}).get("toolName")
            == "ask_csv_formatter_specialist"
        ]
        assert formatter_audit_events == []

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_configured_projection_plan_is_formatter_context_not_executor_save(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        """Flow projection_plan is guidance for the real formatter, not an executor bypass."""
        monkeypatch.setattr(
            "src.lib.curation_workspace.extraction_results.get_agent_curation_metadata",
            lambda _agent_key: {"adapter_key": "gene_expression", "launchable": True},
        )
        formatter_contexts = []
        formatter_invocations = []

        def _fake_get_agent(agent_id, **kwargs):
            agent = MagicMock(spec=Agent, instructions="Base")
            agent.name = {
                "gene_expression": "Gene Expression Extraction Agent",
                "json_formatter": "JSON File Formatter",
            }.get(agent_id, agent_id)
            agent.agent_id = agent_id
            agent.runtime_kwargs = kwargs
            return agent

        mock_get_agent.side_effect = _fake_get_agent

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                if tool_name == "ask_json_formatter_specialist":
                    formatter_invocations.append((tool_name, query))
                    formatter_contexts.extend(agent.runtime_kwargs["additional_runtime_context"])
                    return json.dumps(
                        {
                            "status": "cannot_complete",
                            "saved_file": False,
                            "reason": "literal-only files are not source-backed",
                        }
                    )
                return json.dumps(_structured_step_output("batch smoke finding"))

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        monkeypatch.setattr(
            "src.lib.flows.executor.get_agent_metadata",
            lambda agent_id, **_kwargs: {
                "display_name": {
                    "gene_expression": "Gene Expression Extraction Agent",
                    "json_formatter": "JSON File Formatter",
                }.get(agent_id, agent_id),
                "description": "",
                "category": (
                    "Output" if agent_id == "json_formatter" else "Extraction"
                ),
                "subcategory": (
                    "Formatter" if agent_id == "json_formatter" else "Document"
                ),
                "output_schema_key": None,
                "is_active": True,
                "requires_document": agent_id == "gene_expression",
                "tool_name": {
                    "gene_expression": "ask_gene_expression_specialist",
                    "json_formatter": "ask_json_formatter_specialist",
                }.get(agent_id),
                "curation": ({"adapter_key": "gene_expression", "launchable": True}
                             if agent_id == "gene_expression" else None),
                "curation_metadata": None,
            },
        )

        flow = _make_output_attachment_flow([
            _agent_node("n1", "gene_expression", output_key="expression_output"),
            _agent_node(
                "n2",
                "json_formatter",
                output_key="final_output",
                custom_instructions="Save the literal smoke status JSON artifact.",
            ),
        ], source_node_id="n1", output_node_id="n2")
        flow.flow_definition["nodes"][1]["data"]["projection_plan"] = {
            "format": "json",
            "row_source": "artifact",
            "json_shape": "rows",
            "columns": [
                {
                    "key": "check",
                    "transform": {
                        "type": "literal",
                        "value": "batch_file_output",
                    },
                },
                {
                    "key": "status",
                    "transform": {
                        "type": "literal",
                        "value": "completed",
                    },
                },
            ],
        }

        stub_completed_review(monkeypatch, _structured_step_output("batch smoke finding"))
        tools, _, _, execution_state = get_stub_review_step_tools(
            flow,
            include_unavailable=True,
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "read"})))
        result_text = asyncio.run(
            tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "format"}))
        )

        result = json.loads(result_text)
        assert result["status"] == "cannot_complete"
        assert result["saved_file"] is False
        assert len(formatter_invocations) == 1
        assert formatter_invocations[0][0] == "ask_json_formatter_specialist"
        joined_context = "\n".join(formatter_contexts)
        assert "FLOW FORMATTER SOURCE BUNDLE" in joined_context
        assert "configured_projection_plan" in joined_context
        assert "batch_file_output" in joined_context
        assert execution_state["completed_steps"][-1]["agent_id"] == "json_formatter"
        assert execution_state["completed_steps"][-1]["output"] == result_text

    @pytest.mark.parametrize(
        "agent_id",
        ("csv_formatter", "json_formatter", "chat_output_formatter", "chat_output"),
    )
    def test_legacy_terminal_output_without_binding_is_rejected(self, agent_id):
        flow = _make_flow([_task_input_node(), _agent_node("n1", agent_id)])

        with pytest.raises(ValueError, match="formatter_in_control_flow"):
            get_all_agent_tools(flow, include_unavailable=True)

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_flow_step_query_ignores_supervisor_tool_argument(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        """Step input is rebuilt from flow/task state, not the tool-call argument."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        invocations = []
        captured_contexts = []
        builder = _executor_module().build_extraction_envelope_candidate_with_evidence

        def capture_builder(*args, **kwargs):
            captured_contexts.append(kwargs["metadata"]["execution_context"])
            return builder(*args, **kwargs)

        monkeypatch.setattr(
            _executor_module(), "build_extraction_envelope_candidate_with_evidence", capture_builder
        )

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                invocations.append(query)
                return "ok"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_flow([
            _task_input_node(output_key="task_input_text"),
            _agent_node(
                "n1",
                "gene",
                step_goal="Extract gene assertions.",
            ),
        ])

        tools, _ = get_non_extraction_step_tools(flow, user_query="Original flow input")
        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "supervisor-query"})))

        assert len(invocations) == 1
        assert "supervisor-query" not in invocations[0]
        assert "Original flow input" in invocations[0]
        assert "Extract gene assertions." in invocations[0]
        assert captured_contexts[0]["executed_query"] == invocations[0]
        assert captured_contexts[0]["step_id"] == "n1"
        flow.flow_definition["nodes"][1]["data"]["step_goal"] = "Changed after execution"
        assert "Changed after execution" not in captured_contexts[0]["executed_query"]

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_validation_attachment_schedule_is_recorded_on_completed_step(
        self, mock_get_agent, mock_streaming
    ):
        """Extraction node validation choices should feed runtime scheduling metadata."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return "extracted"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        flow = _make_flow([
            _task_input_node(),
            _agent_node(
                "n1",
                "gene",
                validation_attachments=[
                    _validation_attachment("active-lookup"),
                    _validation_attachment(
                        "manual-opt-out",
                        enabled=False,
                        export_blocking=True,
                    ),
                    _validation_attachment(
                        "future-lookup",
                        state="under_development",
                        enabled=False,
                        required=False,
                        validator_binding_id=None,
                    ),
                ],
            ),
        ])

        schedule = _executor_module().validation_schedule_from_node_data(flow.flow_definition["nodes"][1]["data"])
        assert [item["attachment_id"] for item in schedule["scheduled_validators"]] == [
            "active-lookup"
        ]
        assert [item["attachment_id"] for item in schedule["opt_outs"]] == [
            "manual-opt-out"
        ]
        assert [item["attachment_id"] for item in schedule["inactive_metadata"]] == [
            "future-lookup"
        ]


    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_output_filename_template_sets_step_scoped_formatter_override(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        """Runtime formatter finalize/save honors filename templates during save."""
        observed = {}

        def _fake_get_agent(agent_id, **kwargs):
            agent = MagicMock(spec=Agent, instructions="Base")
            agent.name = {
                "gene": "Gene Specialist",
                "csv_formatter": "CSV File Formatter",
            }.get(agent_id, agent_id)
            agent.agent_id = agent_id
            agent.runtime_kwargs = kwargs
            return agent

        mock_get_agent.side_effect = _fake_get_agent

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                if tool_name == "ask_csv_formatter_specialist":
                    from src.lib.context import get_current_output_filename_stem
                    from src.lib.openai_agents.tools.output_formatter_tools import (
                        build_output_formatter_tools,
                    )

                    async def _fake_save_projected_output(
                        output_format,
                        projection,
                        filename_hint,
                        formatter_agent_id,
                    ):
                        observed["during_save"] = get_current_output_filename_stem()
                        observed["filename_hint"] = filename_hint
                        observed["format"] = output_format
                        observed["formatter_agent_id"] = formatter_agent_id
                        observed["rows"] = projection.rows
                        return {
                            "file_id": "file-template-csv",
                            "filename": "templated.csv",
                            "format": "csv",
                            "size_bytes": 123,
                            "mime_type": "text/csv",
                            "download_url": "/api/files/file-template-csv/download",
                            "created_at": "2026-04-26T00:00:00Z",
                        }

                    # This test isolates filename scoping; source review is
                    # covered by the formatter and persistence suites.
                    for artifact in agent.runtime_kwargs["formatter_bundle"].artifacts:
                        artifact.is_canonical_curation_data = False
                    formatter_tools = build_output_formatter_tools(
                        bundle=agent.runtime_kwargs["formatter_bundle"],
                        output_format=agent.runtime_kwargs["formatter_output_format"],
                        formatter_agent_id=agent.runtime_kwargs["formatter_agent_id"],
                        save_projected_output=_fake_save_projected_output,
                    )
                    finalize_tool = next(
                        tool
                        for tool in formatter_tools
                        if getattr(tool, "name", "") == "finalize_and_save"
                    )
                    tool_ctx = tool_context("finalize_and_save")
                    return await finalize_tool.on_invoke_tool(
                        tool_ctx,
                        json.dumps({"plan_json": "", "filename_hint": "", "requested_identifier_refs": []}),
                    )
                return json.dumps(
                    {
                        "domain_pack_id": "gene",
                        "envelope_id": "env-gene-1",
                        "extracted_objects": [
                            {
                                "object_type": "Gene",
                                "payload": {"symbol": "BRCA1"},
                            }
                        ],
                    }
                )

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("n1", "gene", output_key="gene_output"),
            _agent_node(
                "n2",
                "csv_formatter",
                output_filename_template="{{input_filename_stem}}.csv",
            ),
        ], source_node_id="n1", output_node_id="n2")

        stub_completed_review(monkeypatch, {"domain_pack_id": "gene", "envelope_id": "env-gene-1",
            "extracted_objects": [{"object_type": "Gene", "payload": {"symbol": "BRCA1"}}]})
        tools, _, _, _ = get_stub_review_step_tools(flow, include_unavailable=True, document_name="Smith et al. (2024).pdf")
        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract"})))
        asyncio.run(tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "format now"})))

        from src.lib.context import get_current_output_filename_stem

        assert observed["during_save"] == "Smith_et_al_2024"
        assert observed["filename_hint"] == "Test Flow_csv_export"
        assert observed["format"] == "csv"
        assert observed["formatter_agent_id"] == "csv_formatter"
        assert observed["rows"][0]["object_payload_symbol"] == "BRCA1"
        assert get_current_output_filename_stem() is None

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_curation_prep_step_runs_deterministic_prep(
        self, mock_get_agent, mock_streaming
    ):
        """Curation prep steps should hand upstream flow extractions to the deterministic mapper."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        captured = {}
        persisted_requests = []
        fake_db = MagicMock()
        fake_db.in_transaction.return_value = True
        record_sources = _recording_persist_idempotent_extraction_results(persisted_requests)

        def persist_sources(requests, *, db=None):
            assert db is None  # Source persistence owns its transaction.
            return record_sources(requests)

        def materialize_sources(records, *, db=None):
            assert db is None  # A prep-owned lock must not leak into materialization.
            captured["source_prepared"] = True

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return json.dumps(
                    {
                        "adapter_key": "reference_adapter",
                        "actor": "gene_specialist",
                        "destination": "gene_expression",
                        "confidence": 0.92,
                        "reasoning": "matched",
                        "items": [{"label": "unc-54"}],
                        "raw_mentions": [{"mention": "unc-54"}],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {"candidate_count": 1},
                    }
                )

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        async def _fake_run_curation_prep(
            extraction_results,
            *,
            scope_confirmation,
            persistence_context=None,
            db=None,
        ):
            assert captured["source_prepared"]
            fake_db.commit.assert_not_called()
            captured["extraction_results"] = extraction_results
            captured["scope_confirmation"] = scope_confirmation
            captured["persistence_context"] = persistence_context
            captured["db"] = db
            return SimpleNamespace(
                model_dump_json=lambda: json.dumps(
                    {
                        "candidates": [
                            {
                                "adapter_key": "gene_expression",
                                "profile_key": None,
                                "payload": {"label": "unc-54"},
                                "evidence_records": [
                                    {
                                        "evidence_record_id": "extract-1",
                                        "field_paths": ["label"],
                                        "anchor": {
                                            "anchor_kind": "snippet",
                                            "locator_quality": "exact_quote",
                                            "supports_decision": "supports",
                                            "snippet_text": "unc-54 was observed.",
                                            "sentence_text": "unc-54 was observed.",
                                            "normalized_text": None,
                                            "viewer_search_text": "unc-54 was observed.",
                                            "viewer_highlightable": False,
                                            "page_number": 2,
                                            "page_label": None,
                                            "section_title": "Results",
                                            "subsection_title": None,
                                            "figure_reference": None,
                                            "table_reference": None,
                                            "chunk_ids": ["chunk-1"],
                                        },
                                        "notes": [],
                                    }
                                ],
                                "conversation_context_summary": "Prepared from flow context.",
                            }
                        ],
                        "run_metadata": {
                            "model_name": "deterministic_programmatic_mapper_v1",
                            "token_usage": {
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "total_tokens": 0,
                            },
                            "processing_notes": ["Prepared from flow extraction context."],
                            "warnings": [],
                        },
                    }
                )
            )

        mock_get_agent.side_effect = lambda agent_id, **_kwargs: MagicMock(spec=Agent, instructions="Base")

        with patch("src.lib.flows.executor.run_curation_prep", _fake_run_curation_prep), patch(
            "src.lib.flows.executor.get_current_trace_id",
            lambda: "trace-123",
        ), patch(
            "src.lib.flows.executor.SessionLocal",
            lambda: fake_db,
        ), patch(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            persist_sources,
        ), patch(
            "src.lib.flows.executor._materialize_flow_domain_envelope_records",
            materialize_sources,
        ):
            flow = _make_flow([
                _task_input_node("Prepare the extracted gene-expression findings for review."),
                _agent_node("n1", "gene", step_goal="Extract gene-expression findings"),
                _agent_node(
                    "n2",
                    "curation_prep",
                    step_goal="Prepare candidates for the workspace",
                    custom_instructions="Prioritize experimentally supported findings only.",
                ),
            ])

            tools, created_names = get_non_extraction_step_tools(
                flow,
                document_id="doc-123",
                user_id="user-123",
                session_id="session-123",
                flow_run_id="flow-run-123",
                user_query="Focus on the confirmed findings.",
                doc_context=DocumentContext(document_id="doc-123", user_id="user-123"),
            )

            assert created_names == {"ask_gene_specialist", "ask_curation_prep_specialist"}

            tool_ctx = tool_context("flow_step_tool", run_config=None)
            asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract first"})))
            prep_output = asyncio.run(
                tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "prepare for review"}))
            )

        payload = json.loads(prep_output)
        assert payload["run_metadata"]["model_name"] == "deterministic_programmatic_mapper_v1"
        assert len(captured["extraction_results"]) == 1
        assert UUID(captured["extraction_results"][0].extraction_result_id)
        assert captured["extraction_results"][0].agent_key == "gene"
        assert captured["extraction_results"][0].source_kind is _executor_module().CurationExtractionSourceKind.FLOW
        assert captured["scope_confirmation"].confirmed is True
        assert captured["scope_confirmation"].adapter_keys == ["gene"]
        assert captured["persistence_context"].document_id == "doc-123"
        assert captured["persistence_context"].origin_session_id == "session-123"
        assert captured["persistence_context"].flow_run_id == "flow-run-123"
        assert captured["persistence_context"].trace_id == "trace-123"
        assert captured["persistence_context"].user_id == "user-123"
        assert captured["db"] is fake_db
        assert len(persisted_requests) == 1
        assert persisted_requests[0].idempotency_key
        assert persisted_requests[0].payload_hash
        fake_db.commit.assert_called_once()
        fake_db.close.assert_called_once()
        assert mock_get_agent.call_count == 1

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    @pytest.mark.parametrize("groups", [None, [], ["FB"]])
    def test_curation_handoff_step_runs_deterministic_handoff(
        self, mock_get_agent, mock_streaming, groups
    ):
        """Curation handoff steps should materialize review sessions without an LLM specialist."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        captured = {}
        persisted_requests = []

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return json.dumps(
                    {
                        "adapter_key": "gene",
                        "actor": "gene_specialist",
                        "destination": "gene",
                        "confidence": 0.92,
                        "reasoning": "matched",
                        "items": [{"label": "unc-54"}],
                        "raw_mentions": [{"mention": "unc-54"}],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {"candidate_count": 1},
                    }
                )

            return _tool

        class _FakeSession:
            def __init__(self):
                self.closed = False

            def in_transaction(self):
                return True

            def rollback(self):
                raise AssertionError("successful handoff must not roll back")

            def close(self):
                self.closed = True

        fake_db = _FakeSession()

        async def _fake_run_flow_curation_handoff(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                review_session_ids=["session-gene"],
                adapter_keys=["gene"],
            )

        mock_streaming.side_effect = _make_streaming_tool
        mock_get_agent.side_effect = lambda agent_id, **_kwargs: MagicMock(spec=Agent, instructions="Base")

        def _fake_get_agent_metadata(agent_id, **_kwargs):
            if agent_id == "gene":
                return {
                    "display_name": "Gene",
                    "description": "Extract gene findings",
                    "requires_document": False,
                    "curation": {"adapter_key": "gene"},
                }
            if agent_id == "curation_handoff":
                return {
                    "display_name": "Curation Handoff",
                    "description": "Create review sessions",
                    "requires_document": True,
                    "curation": None,
                }
            raise ValueError(agent_id)

        with patch(
            "src.lib.flows.executor.run_flow_curation_handoff",
            _fake_run_flow_curation_handoff,
        ), patch(
            "src.lib.flows.executor.SessionLocal",
            lambda: fake_db,
        ), patch(
            "src.lib.flows.executor.get_agent_metadata",
            _fake_get_agent_metadata,
        ), patch(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        ), patch(
            "src.lib.flows.executor._materialize_flow_domain_envelope_records",
            lambda *_args, **_kwargs: None,
        ):
            flow = _make_flow([
                _task_input_node("Hand extracted findings to the review workspace."),
                _agent_node("n1", "gene", step_goal="Extract gene findings"),
                _agent_node(
                    "n2",
                    "curation_handoff",
                    step_goal="Create review sessions",
                    custom_instructions="Hand off all supported findings.",
                ),
            ])

            tools, created_names = get_non_extraction_step_tools(
                flow,
                document_id="doc-123",
                user_id="user-123",
                session_id="session-123",
                flow_run_id="flow-run-123",
                user_query="Focus on the confirmed findings.",
                active_groups=groups,
                doc_context=DocumentContext(document_id="doc-123", user_id="user-123"),
            )

            assert created_names == {"ask_gene_specialist", "ask_curation_handoff_specialist"}

            tool_ctx = tool_context("flow_step_tool", run_config=None)
            asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract first"})))
            handoff_output = asyncio.run(
                tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "prepare review"}))
            )

        payload = json.loads(handoff_output)
        assert payload == {
            "review_session_ids": ["session-gene"],
            "adapter_keys": ["gene"],
        }
        assert len(captured["extraction_results"]) == 1
        assert UUID(captured["extraction_results"][0].extraction_result_id)
        assert captured["extraction_results"][0].agent_key == "gene"
        assert captured["document_id"] == "doc-123"
        assert captured["runner_user_id"] == "user-123"
        assert captured["active_groups"] == (tuple(groups) if groups is not None else None)
        assert captured["flow_run_id"] == "flow-run-123"
        assert captured["origin_session_id"] == "session-123"
        assert captured["conversation_summary"] is not None
        assert captured["db"] is fake_db
        assert len(persisted_requests) == 1
        assert persisted_requests[0].idempotency_key
        assert persisted_requests[0].payload_hash
        assert fake_db.closed is True
        assert mock_get_agent.call_count == 1

    @pytest.mark.parametrize(
        "failure_boundary", ["canonical_insert", "materialization", "final_commit"]
    )
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_curation_handoff_source_failure_rolls_back_without_ready_state(
        self, mock_get_agent, mock_streaming, failure_boundary
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        fake_db = MagicMock()
        fake_db.in_transaction.return_value = True

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return json.dumps(_structured_step_output("unc-54"))

            return _tool

        def _fake_get_agent_metadata(agent_id, **_kwargs):
            return {
                "display_name": agent_id,
                "description": agent_id,
                "requires_document": agent_id == "curation_handoff",
                "curation": {"adapter_key": "gene"} if agent_id == "gene" else None,
            }

        def _persist(requests, *, db=None):
            if failure_boundary == "canonical_insert":
                raise RuntimeError("canonical insert failed")
            return _recording_persist_idempotent_extraction_results()(requests, db=db)

        def _materialize(*_args, **_kwargs):
            if failure_boundary == "materialization":
                raise RuntimeError("materialization failed")

        handoff_failure = (
            RuntimeError("final commit failed")
            if failure_boundary == "final_commit"
            else AssertionError("handoff must not run after source failure")
        )

        mock_streaming.side_effect = _make_streaming_tool
        with patch("src.lib.flows.executor.SessionLocal", lambda: fake_db), patch(
            "src.lib.flows.executor.get_agent_metadata", _fake_get_agent_metadata
        ), patch(
            "src.lib.flows.executor.persist_idempotent_extraction_results", _persist
        ), patch(
            "src.lib.flows.executor._materialize_flow_domain_envelope_records", _materialize
        ), patch(
            "src.lib.flows.executor.run_flow_curation_handoff",
            side_effect=handoff_failure,
        ):
            flow = _make_flow([
                _task_input_node("Extract and hand off."),
                _agent_node("n1", "gene", step_goal="Extract genes"),
                _agent_node("n2", "curation_handoff", step_goal="Create review sessions"),
            ])
            tools, _, _, execution_state = get_non_extraction_step_tools(
                flow,
                document_id="doc-123",
                user_id="user-123",
                session_id="session-123",
                flow_run_id="flow-run-123",
                include_unavailable=True,
                doc_context=DocumentContext(document_id="doc-123", user_id="user-123"),
            )
            tool_ctx = tool_context("flow_step_tool", run_config=None)
            asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract"})))
            with pytest.raises(RuntimeError, match=failure_boundary.split("_")[0]):
                asyncio.run(
                    tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "handoff"}))
                )

        assert "curation_handoff" not in execution_state
        assert execution_state["persisted_extraction_results"] == []
        fake_db.rollback.assert_called_once()
        fake_db.close.assert_called_once()

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_curation_prep_step_requires_upstream_extraction_envelope(
        self, mock_get_agent, mock_streaming
    ):
        """Curation prep should fail clearly when earlier flow steps did not produce extraction envelopes."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return "not a structured extraction envelope"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_flow([
            _task_input_node("Prepare the extracted findings for review."),
            _agent_node("n1", "gene", step_goal="Extract gene-expression findings"),
            _agent_node("n2", "curation_prep", step_goal="Prepare candidates for the workspace"),
        ])

        tools, _, _, execution_state = get_non_extraction_step_tools(
            flow,
            document_id="doc-123",
            user_id="user-123",
            session_id="session-123",
            include_unavailable=True,
            doc_context=DocumentContext(document_id="doc-123", user_id="user-123"),
        )

        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract first"})))
        with pytest.raises(
            RuntimeError,
            match="require at least one upstream extraction envelope",
        ):
            asyncio.run(
                tools[1].on_invoke_tool(
                    tool_ctx,
                    json.dumps({"query": "prepare for review"}),
                )
            )

        assert execution_state["next_tool_index"] == 1
        assert len(execution_state["completed_steps"]) == 1
        assert execution_state["completed_steps"][0]["agent_id"] == "gene"

    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_specialist_exception_does_not_complete_or_advance(
        self, mock_get_agent, monkeypatch
    ):
        """The real SDK FunctionTool path must re-raise a failed flow specialist."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")

        async def _raise_sentinel(**_kwargs):
            raise RuntimeError("sentinel specialist failure")

        monkeypatch.setattr(
            "src.lib.openai_agents.agents.supervisor_agent._run_streaming_specialist_tool",
            _raise_sentinel,
        )
        flow = _make_flow([
            _task_input_node("Extract findings."),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        tools, _, _, execution_state = get_non_extraction_step_tools(
            flow,
            include_unavailable=True,
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        with pytest.raises(RuntimeError, match="sentinel specialist failure"):
            asyncio.run(
                tools[0].on_invoke_tool(
                    tool_ctx,
                    json.dumps({"query": "extract"}),
                )
            )

        assert execution_state["completed_steps"] == []
        assert execution_state["next_tool_index"] == 0
        assert execution_state["in_flight_step"] is None

    @patch("src.lib.flows.executor.get_agent_metadata")
    def test_curation_handoff_without_envelope_does_not_create_ready_state(
        self, mock_get_agent_metadata
    ):
        mock_get_agent_metadata.return_value = {
            "display_name": "Curation Handoff",
            "description": "Create review sessions",
            "requires_document": True,
            "curation": None,
        }
        flow = _make_flow([
            _task_input_node("Create review sessions."),
            _agent_node("n1", "curation_handoff", step_goal="Create review sessions"),
        ])
        tools, _, _, execution_state = get_all_agent_tools(
            flow,
            document_id="doc-123",
            user_id="user-123",
            session_id="session-123",
            include_unavailable=True,
            doc_context=DocumentContext(document_id="doc-123", user_id="user-123"),
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)

        with pytest.raises(
            RuntimeError,
            match="require at least one upstream extraction envelope",
        ):
            asyncio.run(
                tools[0].on_invoke_tool(
                    tool_ctx,
                    json.dumps({"query": "prepare review"}),
                )
            )

        assert execution_state["completed_steps"] == []
        assert execution_state["next_tool_index"] == 0
        assert "curation_handoff" not in execution_state
        assert execution_state["in_flight_step"] is None

    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_formatter_exception_does_not_complete_or_advance(
        self, mock_get_agent, monkeypatch
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")

        async def _specialist_result(*, tool_name, **_kwargs):
            if tool_name == "ask_gene_specialist":
                return json.dumps(_structured_step_output("TP53"))
            raise RuntimeError("sentinel formatter failure")

        monkeypatch.setattr(
            "src.lib.openai_agents.agents.supervisor_agent._run_streaming_specialist_tool",
            _specialist_result,
        )
        flow = _make_output_attachment_flow(
            [
                _task_input_node("Read and format the document."),
                _agent_node("n1", "gene", step_goal="Extract genes"),
                _agent_node("n2", "json_formatter", step_goal="Save JSON"),
            ],
            source_node_id="n1",
            output_node_id="n2",
        )
        tools, _, _, execution_state = get_non_extraction_step_tools(
            flow,
            document_id="doc-123",
            user_id="user-123",
            include_unavailable=True,
            doc_context=DocumentContext(document_id="doc-123", user_id="user-123"),
        )
        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(
            tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "read"}))
        )

        with pytest.raises(RuntimeError, match="sentinel formatter failure"):
            asyncio.run(
                tools[1].on_invoke_tool(
                    tool_ctx,
                    json.dumps({"query": "format"}),
                )
            )

        assert execution_state["next_tool_index"] == 1
        assert len(execution_state["completed_steps"]) == 1
        assert execution_state["completed_steps"][0]["agent_id"] == "gene"
        assert execution_state["in_flight_step"] is None


# ===========================================================================
# build_supervisor_instructions – custom instruction annotation & tool refs
# ===========================================================================


class TestBuildSupervisorCustomInstructions:
    """Tests that build_supervisor_instructions annotates customized steps."""

    def test_step_with_custom_instructions_annotated(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes", custom_instructions="WB only"),
        ])
        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_specialist"}
        )
        assert "[has custom instructions]" in result
        assert "Step 1: Gene" in result

    def test_step_without_custom_instructions_not_annotated(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])
        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_specialist"}
        )
        assert "[has custom instructions]" not in result

    def test_empty_custom_instructions_not_annotated(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", custom_instructions=""),
        ])
        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_specialist"}
        )
        assert "[has custom instructions]" not in result

    def test_whitespace_custom_instructions_not_annotated(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", custom_instructions="   "),
        ])
        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_specialist"}
        )
        assert "[has custom instructions]" not in result

    def test_mixed_steps_only_customized_annotated(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes", custom_instructions="WB only"),
            _agent_node("n2", "disease", step_goal="Extract diseases"),
        ])
        result = build_supervisor_instructions(
            flow,
            available_tools={"ask_gene_specialist", "ask_disease_specialist"},
        )
        lines = result.split("\n")
        gene_line = next(line for line in lines if "Gene" in line)
        disease_line = next(line for line in lines if "Disease" in line)
        assert "[has custom instructions]" in gene_line
        assert "[has custom instructions]" not in disease_line

    def test_step_with_include_evidence_annotated(self):
        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("extract", "gene_extractor", step_goal="Extract genes"),
            _agent_node("n1", "chat_output_formatter", step_goal="Format output", include_evidence=True),
        ], source_node_id="extract", output_node_id="n1")
        result = build_supervisor_instructions(
            flow,
            available_tools={
                "ask_gene_extractor_specialist",
                "ask_chat_output_formatter_specialist",
            },
        )
        assert "[includes evidence in output]" in result

    def test_output_formatter_without_flag_defaults_to_include_evidence_annotation(self):
        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("extract", "gene_extractor", step_goal="Extract genes"),
            _agent_node("n1", "chat_output_formatter", step_goal="Format output"),
        ], source_node_id="extract", output_node_id="n1")
        result = build_supervisor_instructions(
            flow,
            available_tools={
                "ask_gene_extractor_specialist",
                "ask_chat_output_formatter_specialist",
            },
        )
        assert "[includes evidence in output]" in result

    def test_output_formatter_false_flag_annotated_as_excluding_evidence(self):
        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("extract", "gene_extractor", step_goal="Extract genes"),
            _agent_node("n1", "chat_output_formatter", step_goal="Format output", include_evidence=False),
        ], source_node_id="extract", output_node_id="n1")
        result = build_supervisor_instructions(
            flow,
            available_tools={
                "ask_gene_extractor_specialist",
                "ask_chat_output_formatter_specialist",
            },
        )
        assert "[excludes evidence from output]" in result

    def test_validation_attachments_are_annotated_as_schedule_metadata(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node(
                "n1",
                "gene_extractor",
                step_goal="Extract genes",
                validation_attachments=[
                    _validation_attachment("active-lookup"),
                    _validation_attachment(
                        "manual-opt-out",
                        enabled=False,
                        export_blocking=True,
                    ),
                    _validation_attachment(
                        "future-lookup",
                        state="under_development",
                        enabled=False,
                        required=False,
                        validator_binding_id=None,
                    ),
                ],
            ),
        ])

        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_extractor_specialist"}
        )

        assert "[schedule 1 validator(s)]" in result
        assert "[validation opt-outs recorded: 1]" in result
        assert "[under-development validators visible: 1]" in result
        assert "do not ask extractor prompts to call validators directly" in result


class TestBuildSupervisorToolRefs:
    """Tests that supervisor instructions name exact tools for every step."""

    def test_duplicate_agents_include_tool_refs(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "disease", step_goal="Extract diseases"),
            _agent_node("n3", "gene", step_goal="Validate genes"),
        ])
        result = build_supervisor_instructions(
            flow,
            available_tools={
                "ask_gene_step1_specialist",
                "ask_disease_specialist",
                "ask_gene_step3_specialist",
            },
        )
        assert "ask_gene_step1_specialist" in result
        assert "ask_gene_step3_specialist" in result
        assert "ask_disease_specialist" in result

    def test_single_agents_include_tool_refs(self):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "disease", step_goal="Extract diseases"),
        ])
        result = build_supervisor_instructions(
            flow,
            available_tools={"ask_gene_specialist", "ask_disease_specialist"},
        )
        assert "Step 1: Gene - Extract genes (use tool: ask_gene_specialist)" in result
        assert (
            "Step 2: Disease - Extract diseases "
            "(use tool: ask_disease_specialist)"
        ) in result


# ===========================================================================
# get_all_agent_tools – created_tool_names return value
# ===========================================================================


class TestGetAllAgentToolsCreatedNames:
    """Tests that get_all_agent_tools returns accurate created_tool_names."""

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_returns_created_tool_names(self, mock_get_agent, mock_streaming):
        """Should return set of tool names that were actually created."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
        ])

        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 2
        assert created_names == {"ask_gene_specialist", "ask_disease_specialist"}

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_skipped_agent_not_in_created_names(self, mock_get_agent, mock_streaming):
        """Agent skipped due to missing metadata should not be in created_names."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "unknown_agent"),  # Not in MOCK_REGISTRY
        ])

        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 1
        assert created_names == {"ask_gene_specialist"}

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_requires_document_skipped_without_doc(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        """Agent requiring document should be skipped when no document_id provided."""
        monkeypatch.setattr(
            "src.lib.flows.executor.get_agent_metadata",
            lambda agent_id, **_kwargs: _metadata_from_registry(
                agent_id,
                {
                    **MOCK_REGISTRY,
                    "pdf_extraction": {
                        "name": "PDF Specialist",
                        "description": "Read PDFs",
                        "requires_document": True,
                    },
                },
            ),
        )
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "pdf_extraction"),
        ])

        # No document_id provided
        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 1
        assert "ask_gene_specialist" in created_names
        assert "ask_pdf_extraction_specialist" not in created_names

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_curation_prep_skipped_without_doc(
        self, mock_get_agent, mock_streaming
    ):
        """Curation prep should follow normal flow document gating when no doc is loaded."""
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "curation_prep"),
        ])

        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 1
        assert "ask_gene_specialist" in created_names
        assert "ask_curation_prep_specialist" not in created_names

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_agent_factory_exception_skipped(self, mock_get_agent, mock_streaming):
        """Agent that throws during creation should be skipped."""
        def raise_for_disease(aid, **kw):
            if aid == "disease":
                raise RuntimeError("Factory failed")
            return MagicMock(spec=Agent, instructions="Base")

        mock_get_agent.side_effect = raise_for_disease
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
        ])

        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 1
        assert created_names == {"ask_gene_specialist"}

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_duplicate_with_one_skipped_names(
        self, mock_get_agent, mock_streaming, monkeypatch
    ):
        """Duplicate agent_id where one step is skipped should only include created tool."""
        monkeypatch.setattr(
            "src.lib.flows.executor.get_agent_metadata",
            lambda agent_id, **_kwargs: _metadata_from_registry(
                agent_id,
                {
                    **MOCK_REGISTRY,
                    "pdf_extraction": {
                        "name": "PDF Specialist",
                        "description": "Read PDFs",
                        "requires_document": True,
                    },
                },
            ),
        )
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _agent_node("n1", "pdf_extraction"),
            _agent_node("n2", "gene"),
            _agent_node("n3", "pdf_extraction"),
        ])

        # No document — both pdf steps skipped
        tools, created_names = get_all_agent_tools(flow)

        assert len(tools) == 1
        assert created_names == {"ask_gene_specialist"}
        assert "ask_pdf_step1_specialist" not in created_names
        assert "ask_pdf_step3_specialist" not in created_names

    @patch("src.lib.flows.executor._runtime_custom_entries")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_custom_agent_tool_names_are_sanitized(
        self, mock_get_agent, mock_streaming, mock_get_agent_metadata
    ):
        """Custom agent IDs with hyphens should be normalized for tool naming."""
        custom_id = "ca_11111111-2222-3333-4444-555555555555"
        mock_get_agent_metadata.return_value = {"n1": {
            "agent_id": custom_id,
            "name": "Doug's Gene Agent",
            "display_name": "Doug's Gene Agent",
            "description": "Custom gene agent",
            "requires_document": False,
            "required_params": [],
            "execution_receipt": {"agent_revision_id": "11111111-2222-3333-4444-555555555555"},
        }}
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([_agent_node("n1", custom_id)])
        tools, created_names = get_all_agent_tools(
            flow, db_user_id=7, model_id_override="flow-model", model_provider_override="openai",
        )

        assert len(tools) == 1
        assert "ask_ca_11111111_2222_3333_4444_555555555555_specialist" in created_names
        assert mock_get_agent.call_args.kwargs["db_user_id"] == 7
        assert "model_id_override" not in mock_get_agent.call_args.kwargs
        assert "model_provider_override" not in mock_get_agent.call_args.kwargs

    @pytest.mark.parametrize("source_mode", ["matching", "changed", "missing"])
    def test_custom_benchmark_node_requires_matching_frozen_source(self, monkeypatch, source_mode):
        from src.lib.benchmarks.source_revisions import benchmark_source_revisions
        from tests.unit.lib.benchmarks.test_source_revisions import source_receipt

        receipt = source_receipt()
        executor = _executor_module()
        monkeypatch.setattr(executor, "_runtime_custom_entries", lambda *a, **kw: {"n1": {
            "agent_id": receipt.agent_key, "name": "Custom extractor",
            "description": "Extract evidence", "requires_document": False, "required_params": [],
            "execution_receipt": receipt.model_dump(mode="json"),
        }})
        normal = MagicMock(side_effect=AssertionError("must not use mutable construction"))
        frozen = MagicMock(return_value=MagicMock(spec=Agent, instructions="Frozen"))
        monkeypatch.setattr(executor, "get_agent_by_id", normal)
        monkeypatch.setattr("src.lib.agent_studio.catalog_service.get_benchmark_agent_by_id", frozen)
        monkeypatch.setattr(executor, "_create_streaming_tool", MagicMock())
        selected = receipt if source_mode == "matching" else receipt.model_copy(update={"revision": 2})
        sources = {} if source_mode == "missing" else {f"agent:{receipt.agent_key}": selected}
        with benchmark_source_revisions(sources):
            tools, _, unavailable, _ = get_all_agent_tools(
                _make_flow([_agent_node("n1", receipt.agent_key)]), db_user_id=7,
                benchmark_routes={}, include_unavailable=True,
            )
        normal.assert_not_called()
        if source_mode == "matching":
            assert len(tools) == 1 and not unavailable
            frozen.assert_called_once()
            assert frozen.call_args.kwargs["benchmark_slot"] == f"agent:{receipt.agent_key}"
            assert "execution_receipt" not in frozen.call_args.kwargs
            assert "execution_revision_id" not in frozen.call_args.kwargs
            assert "model_id_override" not in frozen.call_args.kwargs
        else:
            assert not tools and len(unavailable) == 1
            frozen.assert_not_called()

    @patch("src.lib.flows.executor._runtime_custom_entries")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_empty_metadata_description_uses_fallback_tool_description(
        self, mock_get_agent, mock_streaming, mock_get_agent_metadata
    ):
        """Empty metadata descriptions should fall back to 'Ask the <display_name>'."""
        custom_id = "ca_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        mock_get_agent_metadata.return_value = {"n1": {
            "agent_id": custom_id,
            "name": "Gene Validation Agent (Custom)",
            "display_name": "Gene Validation Agent (Custom)",
            "description": "",
            "requires_document": False,
            "required_params": [],
            "execution_receipt": {"agent_revision_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
        }}
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([_agent_node("n1", custom_id)])
        get_all_agent_tools(flow)

        assert mock_streaming.call_args.kwargs["tool_description"] == "Ask the Gene Validation Agent (Custom)"


# ===========================================================================
# build_supervisor_instructions – unavailable step filtering
# ===========================================================================


class TestBuildSupervisorUnavailableSteps:
    """Tests that supervisor instructions mark unavailable steps correctly."""

    def test_unavailable_step_marked_when_tool_missing(self):
        """Steps whose tools were not created should be marked [unavailable]."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "pdf_extraction", step_goal="Read paper", display_name="PDF Specialist"),
        ])

        # Only gene tool was created (pdf was skipped)
        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_specialist"}
        )

        assert "Step 1: Gene - Extract genes" in result
        assert "[unavailable" in result
        assert "Step 2: PDF Specialist" in result
        # Should NOT have a tool reference for the unavailable step
        assert "ask_pdf_extraction_specialist" not in result

    def test_available_steps_not_marked_unavailable(self):
        """Steps with available tools should not be marked unavailable."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "disease", step_goal="Extract diseases"),
        ])

        result = build_supervisor_instructions(
            flow,
            available_tools={"ask_gene_specialist", "ask_disease_specialist"},
        )

        assert "[unavailable" not in result
        assert "Step 1: Gene - Extract genes" in result
        assert "Step 2: Disease - Extract diseases" in result

    def test_duplicate_agent_one_step_unavailable(self):
        """Duplicate agent where one step's tool was not created."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "pdf_extraction", step_goal="Read abstract", display_name="PDF Specialist"),
            _agent_node("n2", "gene", step_goal="Extract genes"),
            _agent_node("n3", "pdf_extraction", step_goal="Read methods", display_name="PDF Specialist"),
        ])

        # Only step 2 (gene) was created; both pdf steps skipped
        result = build_supervisor_instructions(
            flow, available_tools={"ask_gene_specialist"}
        )

        assert "Step 1: PDF Specialist [unavailable" in result
        assert "Step 2: Gene - Extract genes" in result
        assert "Step 3: PDF Specialist [unavailable" in result
        # No phantom tool references
        assert "ask_pdf_step1_specialist" not in result
        assert "ask_pdf_step3_specialist" not in result

    def test_unavailable_step_suppresses_custom_instruction_annotation(self):
        """Unavailable steps should not show [has custom instructions]."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "pdf_extraction", custom_instructions="Focus on methods",
                        display_name="PDF Specialist"),
        ])

        result = build_supervisor_instructions(
            flow, available_tools=set()  # No tools created
        )

        assert "[unavailable" in result
        assert "[has custom instructions]" not in result


# ===========================================================================
# Flow evidence accumulation
# ===========================================================================


class TestFlowEvidenceAccumulation:
    """Tests flow-step evidence normalization and accumulation state."""

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_repeated_agent_nodes_retain_exact_supervisor_call_parent(
        self, mock_get_agent, mock_streaming,
    ):
        from src.lib.benchmarks.stage_definitions import StageDefinition
        from src.lib.benchmarks.stage_measurements import (
            current_stage, measure_declared_stage, observe_stages, stage_definition_scope,
        )
        from src.lib.openai_agents.provider_usage import (
            begin_provider_invocation, capture_provider_usage, register_provider_tool_calls,
        )

        mock_get_agent.side_effect = lambda *_args, **_kwargs: MagicMock(spec=Agent, instructions="Base")
        observed = []

        def streaming(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def tool(query: str) -> str:
                observed.append(current_stage())
                return json.dumps(_structured_step_output("TP53"))
            return tool

        mock_streaming.side_effect = streaming
        flow = _make_flow([_task_input_node(), _agent_node("n1", "gene"), _agent_node("n2", "gene")])
        tools, _ = get_non_extraction_step_tools(flow)
        definitions = {
            "supervisor": StageDefinition(stage_id="supervisor", role="supervisor"),
            **{node: StageDefinition(stage_id=node, node_id=node, role="extraction", agent_id="gene")
               for node in ("n1", "n2")},
        }
        observer = MagicMock()
        with capture_provider_usage(max_records=2, max_failure_detail_chars=20), observe_stages(observer):
            with stage_definition_scope(definitions), measure_declared_stage("supervisor") as parent:
                pending = [begin_provider_invocation(requested_provider="openai", requested_model="test",
                                                      started_at=1.0) for _ in range(2)]
                for index in (1, 0):  # Response order is not ancestry.
                    register_provider_tool_calls(pending[index], {"output": [
                        {"type": "function_call", "call_id": f"call-{index}"},
                    ]})
                for index, tool in enumerate(tools):
                    ctx = tool_context(tool.name, tool_call_id=f"call-{index}", run_config=None)
                    asyncio.run(tool.on_invoke_tool(ctx, json.dumps({"query": "extract"})))
        assert [stage.identity.node_id for stage in observed] == ["n1", "n2"]
        assert [stage.parent_invocation_sequence for stage in observed] == [1, 2]
        assert all(stage.parent_execution_id == parent.execution_id for stage in observed)
        assert observer.started.call_count == observer.completed.call_count == 3

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_completed_steps_preserve_raw_per_step_evidence_counts(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.side_effect = lambda *_args, **_kwargs: MagicMock(
            spec=Agent,
            instructions="Base",
        )
        evidence_a = _make_evidence_record(
            "TP53",
            verified_quote="TP53 was elevated.",
            chunk_id="chunk-a",
        )
        evidence_b = _make_evidence_record(
            "BRCA1",
            verified_quote="BRCA1 was elevated.",
            chunk_id="chunk-b",
        )
        outputs = iter(
            [
                json.dumps(
                    _structured_step_output(
                        "TP53",
                        evidence_records=[evidence_a, dict(evidence_a)],
                    )
                ),
                json.dumps(
                    _structured_step_output(
                        "BRCA1",
                        evidence_records=[dict(evidence_a), evidence_b],
                    )
                ),
            ]
        )

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return next(outputs)

            return _tool

        mock_streaming.side_effect = _make_streaming_tool

        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract gene matches"),
            _agent_node("n2", "gene", step_goal="Extract confirmation matches"),
        ])

        tools, created_names, _, execution_state = get_non_extraction_step_tools(
            flow,
            include_unavailable=True,
        )

        assert created_names == {
            "ask_gene_step1_specialist",
            "ask_gene_step2_specialist",
        }

        tool_ctx = tool_context("flow_step_tool", run_config=None)
        asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "step one"})))
        asyncio.run(tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "step two"})))

        completed_steps = execution_state["completed_steps"]
        assert len(completed_steps) == 2
        assert completed_steps[0]["evidence_count"] == 1
        assert completed_steps[0]["evidence_records"][0]["entity"] == "TP53"
        assert completed_steps[1]["evidence_count"] == 2
        assert [record["entity"] for record in completed_steps[1]["evidence_records"]] == [
            "TP53",
            "BRCA1",
        ]
        assert len(execution_state["evidence_registry"].records()) == 2


# ===========================================================================
# Backward compatibility
# ===========================================================================


class TestBackwardCompatibility:
    """Flows without custom_instructions should work identically to before."""

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_flow_without_custom_instructions_unchanged(self, mock_get_agent, mock_streaming):
        """A flow with no custom_instructions should produce identical agent tools."""
        base_prompt = "You are the gene specialist."
        mock_agent = MagicMock(spec=Agent)
        mock_agent.instructions = base_prompt
        mock_get_agent.return_value = mock_agent
        mock_streaming.return_value = MagicMock()

        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        tools, created_names = get_all_agent_tools(flow)

        # Agent instructions untouched
        assert mock_agent.instructions == base_prompt
        # Tool was still created
        assert len(tools) == 1
        # Simple tool name (no step number)
        call_kwargs = mock_streaming.call_args.kwargs
        assert call_kwargs["tool_name"] == "ask_gene_specialist"

    def test_supervisor_instructions_without_custom_unchanged(self):
        """Supervisor instructions should have no custom annotation markers."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "disease", step_goal="Extract diseases"),
        ])
        result = build_supervisor_instructions(
            flow,
            available_tools={"ask_gene_specialist", "ask_disease_specialist"},
        )

        assert "[has custom instructions]" not in result
        assert "Step 1: Gene - Extract genes (use tool: ask_gene_specialist)" in result
        assert (
            "Step 2: Disease - Extract diseases "
            "(use tool: ask_disease_specialist)"
        ) in result


# ===========================================================================
# create_flow_supervisor – fail-fast when no tools created
# ===========================================================================


class TestFlowSupervisorPromptCacheKey:
    """ALL-1284: one stable prompt cache key per saved flow, not per run."""

    @patch("src.lib.flows.executor.build_model_settings")
    @patch("src.lib.flows.executor.get_model_for_agent", return_value="gpt-6.1-sol")
    @patch("src.lib.flows.executor.get_agent_config")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_key_is_stable_across_documents_and_differs_per_flow(
        self,
        mock_get_agent,
        mock_streaming,
        mock_config,
        mock_model,
        mock_settings,
    ):
        from src.lib.openai_agents.config import build_prompt_cache_key

        mock_config.return_value = MagicMock(model="gpt-6.1-sol", temperature=None, reasoning="low")
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()
        mock_settings.return_value = ModelSettings()

        def key_for(flow, **kwargs):
            kwargs["doc_context"] = DocumentContext(document_id=kwargs["document_id"], user_id="user")
            create_flow_supervisor(flow, **kwargs)
            identity = mock_settings.call_args.kwargs["prompt_cache"]
            assert identity.agent_key == "flow_supervisor"
            return build_prompt_cache_key(identity, model="gpt-6.1-sol")

        nodes = [_task_input_node(), _agent_node("n1", "gene", step_goal="Extract genes")]
        first = key_for(_make_flow(nodes), document_id="doc-1", document_name="paper-1.pdf")
        second = key_for(_make_flow(nodes), document_id="doc-2", document_name="paper-2.pdf")
        edited_flow = _make_flow(
            [_task_input_node(), _agent_node("n1", "gene", step_goal="Extract alleles")]
        )
        other_flow = _make_flow(nodes)
        other_flow.id = "22222222-2222-2222-2222-222222222222"

        assert first == second
        assert key_for(edited_flow, document_id="doc-1") != first
        assert key_for(other_flow, document_id="doc-1") != first


class TestCreateFlowSupervisorNoTools:
    """Unavailable steps remain visible for the executor's structured preflight failure."""

    @patch("src.lib.flows.executor.build_model_settings")
    @patch("src.lib.flows.executor.get_model_for_agent")
    @patch("src.lib.flows.executor.get_agent_config")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_preserves_unavailable_steps_when_no_tools_created(
        self,
        mock_get_agent,
        mock_streaming,
        mock_config,
        mock_model,
        mock_settings,
        monkeypatch,
    ):
        """Even an all-unavailable flow reaches the actionable preflight outcome."""
        monkeypatch.setattr(
            "src.lib.flows.executor.get_agent_metadata",
            lambda agent_id, **_kwargs: _metadata_from_registry(
                agent_id,
                {
                    "pdf_extraction": {
                        "name": "PDF Specialist",
                        "description": "Read PDFs",
                        "requires_document": True,
                    }
                },
            ),
        )
        mock_config.return_value = MagicMock(model="gpt-6.1-sol", temperature=0.0, reasoning=None)

        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "pdf_extraction", step_goal="Read paper"),
            _agent_node("n2", "pdf_extraction", step_goal="Extract data"),
        ])

        mock_model.return_value = "gpt-6.1-sol"
        mock_settings.return_value = ModelSettings()
        supervisor = create_flow_supervisor(flow, document_id=None)
        assert len(supervisor._flow_unavailable_steps) == 2
        assert [tool.name for tool in supervisor.tools] == ["inspect_results", "read_export_details"]

    @patch("src.lib.flows.executor.build_model_settings")
    @patch("src.lib.flows.executor.get_model_for_agent", return_value="gpt-6.1-sol")
    @patch("src.lib.flows.executor.get_agent_config")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_does_not_raise_when_tools_created(
        self,
        mock_get_agent,
        mock_streaming,
        mock_config,
        mock_model,
        mock_settings,
        monkeypatch,
    ):
        """Should NOT raise when at least one tool is created."""
        monkeypatch.delenv("FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED", raising=False)
        mock_config.return_value = MagicMock(model="gpt-6.1-sol", temperature=0.0, reasoning=None)
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()
        mock_settings.return_value = ModelSettings()

        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        # Should not raise
        supervisor = create_flow_supervisor(flow)
        assert supervisor is not None
        assert mock_settings.call_args.kwargs["parallel_tool_calls"] is False

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor.build_model_settings")
    @patch("src.lib.flows.executor.get_model_for_agent", return_value="gpt-6.1-sol")
    @patch("src.lib.flows.executor.get_agent_config")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_preferred_followup_tool_accepts_only_bound_authorized_refs(
        self,
        mock_get_agent,
        mock_streaming,
        mock_config,
        mock_model,
        mock_settings,
        monkeypatch,
    ):
        executor = _executor_module()
        result_ref = "extraction-result:22222222-2222-2222-2222-222222222222"
        inspection_calls = []

        async def _inspect_results(**kwargs):
            inspection_calls.append(kwargs)
            return json.dumps({"status": "ok", "result_ref": kwargs["result_ref"]})

        monkeypatch.setattr("src.lib.openai_agents.result_inspection_tool.inspect_results", _inspect_results)
        mock_config.return_value = MagicMock(
            model="gpt-6.1-sol", temperature=0.0, reasoning=None
        )
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()
        mock_settings.return_value = ModelSettings()
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])
        context = executor.PreferredFlowInspectionContext(
            flow_id=str(flow.id),
            flow_run_id="prior-run",
            document_id=None,
            result_refs=(result_ref,),
        )

        supervisor = create_flow_supervisor(flow, inspection_context=context)
        inspect_tool = next(tool for tool in supervisor.tools if tool.name == "inspect_results")
        tool_ctx = tool_context("inspect_results", run_config=None)
        rejected = await inspect_tool.on_invoke_tool(
            tool_ctx,
            json.dumps(
                {
                    "action": "summary",
                    "result_ref": (
                        "extraction-result:33333333-3333-3333-3333-333333333333"
                    ),
                }
            ),
        )
        accepted = await inspect_tool.on_invoke_tool(
            tool_ctx,
            json.dumps({"action": "summary", "result_ref": result_ref}),
        )

        assert json.loads(rejected)["error_code"] == "unauthorized_bound_ref"
        assert json.loads(accepted)["status"] == "ok"
        assert not supervisor.tool_use_behavior(None, [SimpleNamespace(tool=inspect_tool, output=accepted)]).is_final_output
        assert inspection_calls == [
            {
                "action": "summary",
                "query": None,
                "result_ref": result_ref,
                "target": "latest",
                "result_view": "original",
                "envelope_revision": None,
                "authorized_refs": {result_ref: {"user_id": None, "origin_session_id": None, "document_id": None, "flow_run_id": "prior-run"}},
                "adapter_keys": None,
                "flow_run_id": None,
                "object_ref": None,
                "field_path": None,
                "limit": None,
                "cursor": None,
                "object_type": None,
                "status": None,
                "validation_state": None,
                "severity": None,
                "fields": None,
                "finding_ref": None,
                "validator_result_key": None,
                "detail_path": None,
                "result_sha256": None,
            }
        ]
        assert supervisor._flow_execution_state["inspected_result_refs"] == {
            result_ref
        }
        assert result_ref not in supervisor.instructions
        assert result_ref in supervisor.run_developer_context
        assert "do not call any configured" in supervisor.run_developer_context
        assert "flow-step tool" in supervisor.run_developer_context

        for action in ("help", "Help", " HELP ", "", "   "):
            supervisor._flow_execution_state["inspected_result_refs"].clear()
            await inspect_tool.on_invoke_tool(tool_ctx, json.dumps({"action": action, "result_ref": result_ref}))
            assert supervisor._flow_execution_state["inspected_result_refs"] == set()

        async def _inaccessible_result(**_kwargs):
            return json.dumps({"status": "no_context", "error_code": "no_context"})

        supervisor._flow_execution_state["inspected_result_refs"].clear()
        monkeypatch.setattr("src.lib.openai_agents.result_inspection_tool.inspect_results", _inaccessible_result)
        inaccessible = await inspect_tool.on_invoke_tool(
            tool_ctx,
            json.dumps({"action": "summary", "result_ref": result_ref}),
        )
        assert json.loads(inaccessible)["status"] == "no_context"
        assert supervisor._flow_execution_state["inspected_result_refs"] == set()

        async def _empty_result(**kwargs):
            collection_key = "results" if kwargs["action"] == "list" else "matches"
            return json.dumps(
                {"status": "ok", "total_count": 0, collection_key: []}
            )

        monkeypatch.setattr("src.lib.openai_agents.result_inspection_tool.inspect_results", _empty_result)
        for action in ("list", "search", " List", "SEARCH "):
            empty = await inspect_tool.on_invoke_tool(
                tool_ctx,
                json.dumps({"action": action, "result_ref": result_ref}),
            )
            assert json.loads(empty)["total_count"] == 0
            assert supervisor._flow_execution_state["inspected_result_refs"] == set()

    @patch("src.lib.flows.executor.build_model_settings")
    @patch("src.lib.flows.executor.get_model_for_agent", return_value="gpt-6.1-sol")
    @patch("src.lib.flows.executor.get_agent_config")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_parallel_tool_calls_honors_flow_override(
        self,
        mock_get_agent,
        mock_streaming,
        mock_config,
        mock_model,
        mock_settings,
        monkeypatch,
    ):
        """Flow-specific override should be forwarded without affecting chat supervisors."""
        monkeypatch.setenv("FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED", "true")
        mock_config.return_value = MagicMock(model="gpt-6.1-sol", temperature=0.0, reasoning=None)
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()
        mock_settings.return_value = ModelSettings()

        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        supervisor = create_flow_supervisor(flow)

        assert supervisor is not None
        assert mock_settings.call_args.kwargs["parallel_tool_calls"] is True


# ===========================================================================
# execute_flow – fail-fast on specialist/runtime errors
# ===========================================================================


class TestExecuteFlowTermination:
    """Tests flow-level termination behavior for success and failure paths."""

    @pytest.mark.asyncio
    async def test_document_prefetch_has_owned_flow_accounting_before_supervisor(self, monkeypatch):
        from src.lib.cost_ledger.runtime_context import current_runtime_cost_context
        from src.lib.observability.cost_context import current_cost_context
        flow = _make_flow([_task_input_node(), _agent_node("n1", "gene")])
        captured = []

        async def fetch(*args):
            captured.append((current_runtime_cost_context(), current_cost_context()))
            raise RuntimeError("prefetch sentinel")

        monkeypatch.setattr("src.lib.flows.executor.DocumentContext.fetch", fetch)
        stream = _executor_module().execute_flow(
            flow, "owner", "session", document_id="document", cost_run_id="turn", flow_run_id="flow-run",
        )
        with pytest.raises(RuntimeError, match="prefetch sentinel"):
            await anext(stream)
        accounting, trace = captured[0]
        assert accounting.owner_subject == "owner" and accounting.session_id == "session"
        assert accounting.run_id == trace["run_id"] == "turn"
        assert accounting.flow_run_id == "flow-run" and accounting.job_id is None
        assert accounting.document_id == "document" and accounting.activity == "extraction_flow"
        assert current_runtime_cost_context() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent_id,reason,reason_code,advice", [
        ("pdf_extraction", "requires document", "document_required", "Open Documents"),
        ("allele_validation", "raw attachment-only policy reason", "attachment_only_validator",
         "validators cannot be flow steps"),
        ("missing_agent", "agent could not be resolved", "agent_unresolvable", "available agent"),
        ("broken_agent", "private configuration must not leak", "agent_unavailable", "available agent"),
        ("disabled_agent", "provider_disabled", "provider_disabled", "approved model"),
    ])
    async def test_unavailable_step_fails_before_runner_or_formatter(
        self, monkeypatch, agent_id, reason, reason_code, advice,
    ):
        flow = _make_output_attachment_flow([
            _task_input_node(), _agent_node("n1", agent_id), _agent_node("n2", "chat_output"),
        ], source_node_id="n1", output_node_id="n2")
        original_definition = deepcopy(flow.flow_definition)
        supervisor = SimpleNamespace(_flow_unavailable_steps=[{
            "step": 1, "agent_id": agent_id, "agent_name": "Required step", "reason": reason,
            "error_code": "provider_disabled" if agent_id == "disabled_agent" else None,
            "reason_code": reason_code, "checking_extractors": [], "custom_detail": False, "owner": True,
        }])
        monkeypatch.setattr("src.lib.flows.executor.create_flow_supervisor", lambda **kwargs: supervisor)
        monkeypatch.setattr("src.lib.flows.executor.build_flow_prompt", lambda *args: "fixture")
        monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed",
                            lambda **kwargs: pytest.fail("Invalid flow started the model"))
        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        assert [event["type"] for event in events] == ["FLOW_STARTED", "FLOW_ERROR", "FLOW_FINISHED"]
        if agent_id == "disabled_agent":
            assert events[1]["details"]["reason"] == "provider_disabled"
            assert "disabled by policy" in events[1]["details"]["message"]
            assert "approved model" in events[1]["details"]["message"]
            assert "load a document" not in events[1]["details"]["message"]
        else:
            assert events[1]["details"]["reason"] == "flow_step_unavailable"
            assert reason not in str(events)
        assert advice in events[1]["details"]["message"]
        assert events[1]["details"]["unavailable_steps"][0]["reason_code"] == reason_code
        assert events[-1]["data"]["unavailable_step_reason_codes"] == [
            {"step": 1, "reason_code": reason_code},
        ]
        assert events[-1]["data"]["status"] == "failed"
        assert events[-1]["data"]["output_status"] == "none"
        assert events[-1]["data"]["output_count"] == 0
        assert flow.flow_definition == original_definition

    @pytest.mark.asyncio
    async def test_stops_immediately_on_specialist_error(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "SPECIALIST_ERROR",
                "details": {"error": "Gene Validation did not call required AGR DB tools"},
            }
            # If execute_flow does not break, this would leak through.
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        assert "FLOW_STARTED" in event_types
        assert "SPECIALIST_ERROR" in event_types
        assert "FLOW_ERROR" in event_types
        assert "RUN_FINISHED" not in event_types
        assert "CHAT_OUTPUT_READY" not in event_types

        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert flow_finished["data"]["failure_reason"] is not None

    @pytest.mark.asyncio
    async def test_passes_prompt_as_context_messages_to_runner(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])
        captured = {}
        construction_order = []

        monkeypatch.setattr(
            "src.lib.flows.executor.clear_pending_configs",
            lambda: construction_order.append("clear"),
        )

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: (
                construction_order.append("build"),
                MagicMock(name="Flow Supervisor"),
            )[-1],
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**kwargs):
            captured.update(kwargs)
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                chat_route_mode="flow",
                chat_route_target_id="flow-123",
            )
        ]

        assert events[0]["type"] == "FLOW_STARTED"
        assert captured["context_messages"] == [{"role": "user", "content": "run flow"}]
        assert captured["trace_context"] is None
        assert captured["chat_route_mode"] == "flow"
        assert captured["chat_route_target_id"] == "flow-123"
        assert captured["propagate_runtime_exceptions"] is True
        assert construction_order == ["clear", "build"]

    @pytest.mark.asyncio
    async def test_marks_flow_failed_when_supervisor_stops_before_all_steps(
        self, monkeypatch
    ):
        """A multi-step flow must not complete when the supervisor skips later tools."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "disease_extractor", step_goal="Extract disease"),
            _agent_node("n2", "phenotype_extractor", step_goal="Extract phenotype"),
        ])
        completed_step = _make_completed_step(
            agent_id="disease_extractor",
            agent_name="Disease Extractor",
            tool_name="ask_disease_extractor_specialist",
            step=1,
            adapter_key="disease",
            payload=_structured_step_output(
                "DOID:0080600",
                actor="disease_extractor",
                destination="disease",
            ),
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            completed_step,
            ordered_tool_names=[
                "ask_disease_extractor_specialist",
                "ask_phenotype_extractor_specialist",
            ],
        )

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            lambda *_args, **_kwargs: pytest.fail(
                "incomplete flows must not persist final extraction results"
            ),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_disease_extractor_specialist"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        assert "FLOW_ERROR" in event_types
        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "incomplete_flow_steps"
        assert flow_error["details"]["missing_steps"] == [
            {"step": 2, "tool_name": "ask_phenotype_extractor_specialist"}
        ]
        assert "RUN_FINISHED" not in event_types
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert "step 2" in (flow_finished["data"]["failure_reason"] or "")

    @pytest.mark.asyncio
    async def test_inspection_only_followup_completes_without_specialist_redispatch(
        self, monkeypatch
    ):
        executor = _executor_module()
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "disease_extractor", step_goal="Extract disease"),
            _agent_node("n2", "phenotype_extractor", step_goal="Extract phenotype"),
        ])
        result_ref = "extraction-result:22222222-2222-2222-2222-222222222222"
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            ordered_tool_names=[
                "ask_disease_extractor_specialist",
                "ask_phenotype_extractor_specialist",
            ]
        )
        supervisor._flow_execution_state["inspected_result_refs"] = {result_ref}
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "inspect the prior results",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            lambda *_args, **_kwargs: pytest.fail(
                "inspection-only follow-ups must not persist new extraction artifacts"
            ),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-2"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "inspect_results"},
            }
            yield {
                "type": "RUN_FINISHED",
                "data": {"response": "The prior result contains one disease."},
            }

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )
        context = executor.PreferredFlowInspectionContext(
            flow_id=str(flow.id),
            flow_run_id="prior-run",
            document_id=None,
            result_refs=(result_ref,),
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                user_query="What disease was found?",
                chat_route_mode="flow",
                chat_route_target_id=str(flow.id),
                inspection_context=context,
            )
        ]

        assert not any(
            (event.get("details") or {}).get("toolName", "").startswith("ask_")
            for event in events
        )
        chat_output = next(e for e in events if e.get("type") == "CHAT_OUTPUT_READY")
        assert chat_output["details"]["inspection_only"] is True
        flow_finished_data = next(e for e in events if e.get("type") == "FLOW_FINISHED")["data"]
        assert chat_output["details"]["flow_run_id"] == flow_finished_data["flow_run_id"]
        assert "document_id" in chat_output["details"]
        assert chat_output["details"]["inspected_result_refs"] == [result_ref]
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["completion_mode"] == "inspection_only"
        assert flow_finished["data"]["extraction_result_refs"] == []

    @pytest.mark.asyncio
    async def test_failed_inspection_does_not_bypass_required_steps(self, monkeypatch):
        executor = _executor_module()
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "disease_extractor", step_goal="Extract disease"),
        ])
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            ordered_tool_names=["ask_disease_extractor_specialist"]
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "inspect prior results",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-2"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "inspect_results"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "unsupported"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )
        context = executor.PreferredFlowInspectionContext(
            flow_id=str(flow.id),
            flow_run_id="prior-run",
            document_id=None,
            result_refs=(
                "extraction-result:22222222-2222-2222-2222-222222222222",
            ),
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                chat_route_mode="flow",
                chat_route_target_id=str(flow.id),
                inspection_context=context,
            )
        ]

        flow_error = next(e for e in events if e.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "incomplete_flow_steps"
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"

    @pytest.mark.asyncio
    @patch("src.lib.flows.executor.build_model_settings")
    @patch("src.lib.flows.executor.get_model_for_agent", return_value="gpt-6.1-sol")
    @patch("src.lib.flows.executor.get_agent_config")
    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    async def test_empty_bound_search_does_not_bypass_required_steps(
        self,
        mock_get_agent,
        mock_streaming,
        mock_config,
        mock_model,
        mock_settings,
        monkeypatch,
    ):
        executor = _executor_module()
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])
        result_ref = "extraction-result:22222222-2222-2222-2222-222222222222"
        context = executor.PreferredFlowInspectionContext(
            flow_id=str(flow.id),
            flow_run_id="prior-run",
            document_id=None,
            result_refs=(result_ref,),
        )

        async def _empty_search(**_kwargs):
            return json.dumps(
                {"status": "ok", "total_count": 0, "matches": []}
            )

        monkeypatch.setattr("src.lib.openai_agents.result_inspection_tool.inspect_results", _empty_search)
        mock_config.return_value = MagicMock(
            model="gpt-6.1-sol", temperature=0.0, reasoning=None
        )
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        mock_streaming.return_value = MagicMock()
        mock_settings.return_value = ModelSettings()
        supervisor = create_flow_supervisor(flow, inspection_context=context)
        inspect_tool = next(
            tool for tool in supervisor.tools if tool.name == "inspect_results"
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "inspect prior results",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            tool_ctx = tool_context("inspect_results", run_config=None)
            response = await inspect_tool.on_invoke_tool(
                tool_ctx,
                json.dumps({"action": "search", "result_ref": result_ref}),
            )
            assert json.loads(response)["total_count"] == 0
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-2"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "inspect_results"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "no matches"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                chat_route_mode="flow",
                chat_route_target_id=str(flow.id),
                inspection_context=context,
            )
        ]

        assert supervisor._flow_execution_state["inspected_result_refs"] == set()
        flow_error = next(e for e in events if e.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "incomplete_flow_steps"
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert flow_finished["data"].get("completion_mode") != "inspection_only"

    @pytest.mark.asyncio
    async def test_attempted_specialist_prevents_inspection_only_completion(
        self, monkeypatch
    ):
        executor = _executor_module()
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "disease_extractor", step_goal="Extract disease"),
        ])
        result_ref = "extraction-result:22222222-2222-2222-2222-222222222222"
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            ordered_tool_names=["ask_disease_extractor_specialist"]
        )
        supervisor._flow_execution_state["inspected_result_refs"] = {result_ref}
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "inspect prior results",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-2"}}
            yield {
                "type": "TOOL_START",
                "details": {"toolName": "ask_disease_extractor_specialist"},
            }
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "inspect_results"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "partial answer"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )
        context = executor.PreferredFlowInspectionContext(
            flow_id=str(flow.id),
            flow_run_id="prior-run",
            document_id=None,
            result_refs=(result_ref,),
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                chat_route_mode="flow",
                chat_route_target_id=str(flow.id),
                inspection_context=context,
            )
        ]

        assert not any(
            (event.get("details") or {}).get("inspection_only") is True
            for event in events
        )
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"

    @pytest.mark.asyncio
    async def test_converts_run_error_into_flow_error(self, monkeypatch, caplog):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "curation_prep", step_goal="Prepare candidates"),
        ])

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "RUN_ERROR",
                "data": {
                    "message": (
                        "Curation prep flow steps require at least one upstream extraction envelope."
                    ),
                    "trace_id": "trace-1",
                },
            }

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )
        caplog.set_level(logging.ERROR, logger="src.lib.flows.executor")

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        assert "RUN_ERROR" in event_types
        assert "FLOW_ERROR" in event_types
        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "run_error"
        assert "failed during execution" in flow_error["details"]["message"]

        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert flow_finished["data"]["failure_reason"] == (
            "Curation prep flow steps require at least one upstream extraction envelope."
        )
        propagation_logs = [
            record
            for record in caplog.records
            if record.message.startswith("[Flow Executor] Run error")
        ]
        assert len(propagation_logs) == 1
        assert propagation_logs[0].sentry_skip_event is True

    @pytest.mark.asyncio
    async def test_marks_completed_on_chat_output_ready(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        assert "FLOW_ERROR" not in event_types
        assert "CHAT_OUTPUT_READY" in event_types
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["failure_reason"] is None
        assert flow_finished["data"]["output_status"] == "complete"

    @pytest.mark.asyncio
    async def test_non_fatal_specialist_error_does_not_fail_flow(self, monkeypatch):
        """Warning-level / non-fatal specialist errors must not abort the flow.

        The domain-envelope validator dispatch marks recoverable, lookup-heavy
        validator failures (e.g. experimental_condition hitting MaxTurnsExceeded)
        as ``fatal: False`` / ``severity: "warning"`` and records them as an OPEN
        ``validator_error`` finding for curator review. The flow must surface the
        event but keep going so the already-persisted extraction still produces a
        terminal output instead of being discarded.
        """
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "SPECIALIST_ERROR",
                "details": {
                    "error": "experimental_condition validator exceeded turn budget",
                    "fatal": False,
                    "severity": "warning",
                },
            }
            # Flow must continue past the non-fatal error and reach a terminal.
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        # The SPECIALIST_ERROR is still surfaced for visibility ...
        assert "SPECIALIST_ERROR" in event_types
        # ... but it must NOT be converted into a flow failure.
        assert "FLOW_ERROR" not in event_types
        assert "CHAT_OUTPUT_READY" in event_types

        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["failure_reason"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("category,retryable", [("persistence_failed", False), ("context_limit", False), ("provider_unavailable", True), ("pdf_read_failed", False)])
    async def test_fatal_specialist_error_still_fails_flow(self, monkeypatch, category, retryable):
        """A genuinely-fatal specialist error (no fatal:False / warning) must fail."""
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "SPECIALIST_ERROR",
                "details": {
                    "error": "Gene Validation did not call required AGR DB tools",
                    "severity": "error",
                    "failure_category": category,
                    "provider": "openai",
                    "error_type": "SpecialistOutputError",
                },
            }
            # Must NOT leak through: a fatal error aborts the flow before this.
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        assert "SPECIALIST_ERROR" in event_types
        assert "FLOW_ERROR" in event_types
        assert "CHAT_OUTPUT_READY" not in event_types
        flow_error = next(e for e in events if e.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "specialist_step_failed"

        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert flow_finished["data"]["failure_reason"] is not None

        from src.lib.flows.outcome import FlowRunOutcome
        from src.lib.openai_agents.curator_errors import failure_for_event
        outcome = FlowRunOutcome()
        for event in events:
            outcome.observe({**event, **(event.get("data") or {})})
        assert outcome.failure_category == category
        assert outcome.failure_provider == "openai"
        failure = failure_for_event({"failure_category": outcome.failure_category, "provider": outcome.failure_provider})
        assert failure.retryable is retryable

    @pytest.mark.asyncio
    async def test_defers_file_ready_until_terminal_step_state_is_recorded(
        self, monkeypatch
    ):
        """Direct formatter projection can emit FILE_READY before TOOL_COMPLETE."""

        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("n1", "pdf_extraction", step_goal="Read document"),
            _agent_node("n2", "json_formatter", step_goal="Save JSON"),
        ], source_node_id="n1", output_node_id="n2")
        pdf_step = {
            "step": 1,
            "node_id": "n1",
            "agent_id": "pdf_extraction",
            "agent_name": "PDF Extraction",
            "tool_name": "ask_pdf_extraction_specialist",
            "output": "PDF specialist completed document access for batch smoke.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        formatter_step = {
            "step": 2,
            "node_id": "n2",
            "agent_id": "json_formatter",
            "agent_name": "JSON Formatter",
            "tool_name": "ask_json_formatter_specialist",
            "output": '{"file_path": "smoke.json"}',
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            pdf_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_json_formatter_specialist",
            ],
        )

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "FILE_READY",
                "details": {
                    "file_path": "smoke.json",
                    "filename": "smoke.json",
                    "formatter_node_id": "n2",
                    "source_node_id": "n1",
                    "source_node_ids": ["n1"],
                },
            }
            supervisor._flow_execution_state["completed_steps"].append(formatter_step)
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_json_formatter_specialist"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        event_types = [event.get("type") for event in events]

        assert "FLOW_ERROR" not in event_types
        assert "FILE_READY" in event_types
        assert event_types.index("TOOL_COMPLETE") < event_types.index("FILE_READY")
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "scenario",
        [
            "file_only",
            "file_and_chat_output",
            "failed_after_file_and_run_finished",
            "late_budget_expired",
            "closing_answer_failed",
        ],
    )
    async def test_file_formatter_run_finished_precedence_and_failure_suppression(
        self, monkeypatch, caplog, scenario
    ):
        """File-only completions yield RUN_FINISHED; chat outputs and failures suppress it."""
        from src.lib.flows.outcome import FlowRunOutcome
        from src.lib.openai_agents.paper_run_budget import PaperRunBudgetExceededError

        nodes = [
            _task_input_node(),
            _agent_node("n1", "gene_extractor", step_goal="Extract genes"),
            _agent_node("n2", "tsv_formatter", step_goal="Save TSV"),
        ]
        output_node_ids: str | list[str] = "n2"
        ordered_tools = [
            "ask_gene_extractor_specialist",
            "ask_tsv_formatter_specialist",
        ]
        if scenario == "file_and_chat_output":
            nodes.append(
                _agent_node("n3", "chat_output_formatter", step_goal="Render summary")
            )
            output_node_ids = ["n2", "n3"]
            ordered_tools.append("ask_chat_output_formatter_specialist")

        flow = _make_output_attachment_flow(
            nodes,
            source_node_id="n1",
            output_node_id=output_node_ids,
        )
        extraction_step = (
            _make_completed_step(
                agent_id="gene_extractor",
                agent_name="Gene Extractor",
                tool_name="ask_gene_extractor_specialist",
                step=1,
                adapter_key="gene",
                payload=_structured_step_output(
                    "FBgn0001",
                    actor="gene_extractor",
                    destination="gene",
                ),
            )
            if scenario == "failed_after_file_and_run_finished"
            else {
                "step": 1,
                "node_id": "n1",
                "agent_id": "gene_extractor",
                "agent_name": "Gene Extractor",
                "tool_name": "ask_gene_extractor_specialist",
                "output": "Extracted reagents.",
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            }
        )
        extraction_step["node_id"] = "n1"
        tsv_step = {
            "step": 2,
            "node_id": "n2",
            "agent_id": "tsv_formatter",
            "agent_name": "TSV Formatter",
            "tool_name": "ask_tsv_formatter_specialist",
            "output": '{"file_id": "file-tsv"}',
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        chat_step = {
            "step": 3,
            "node_id": "n3",
            "agent_id": "chat_output_formatter",
            "agent_name": "Chat Output Formatter",
            "tool_name": "ask_chat_output_formatter_specialist",
            "output": '{"delivered": true}',
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            extraction_step,
            ordered_tool_names=ordered_tools,
        )
        runtime_reports = []
        if scenario == "closing_answer_failed":
            supervisor._flow_execution_state["user_query_requires_answer"] = True
            monkeypatch.setattr(
                "src.lib.flows.executor.report_runtime_exception",
                lambda exc, **kwargs: runtime_reports.append({"exc": exc, **kwargs}) or True,
            )
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        if scenario == "failed_after_file_and_run_finished":
            monkeypatch.setattr(
                "src.lib.flows.executor.DocumentContext.fetch",
                AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
            )
            monkeypatch.setattr(
                "src.lib.flows.executor.persist_idempotent_extraction_results",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    RuntimeError("persistence unavailable")
                ),
            )
            monkeypatch.setattr(
                "src.lib.flows.executor.report_runtime_exception",
                lambda *_args, **_kwargs: True,
            )
        elif scenario == "late_budget_expired":
            wall_clock_calls = 0

            def _check_wall_clock():
                nonlocal wall_clock_calls
                wall_clock_calls += 1
                if wall_clock_calls >= 2:
                    raise PaperRunBudgetExceededError(
                        limit_type="wall_clock_seconds",
                        limit=60.0,
                        observed=61.0,
                    )

            budget = SimpleNamespace(exceeded_error=None, check_wall_clock=_check_wall_clock)
            monkeypatch.setattr("src.lib.flows.executor.current_paper_run_budget", lambda: budget)
            monkeypatch.setattr(
                "src.lib.flows.executor.report_paper_run_budget_exceeded",
                lambda *_args, **_kwargs: True,
            )

        supervisor_answer = (
            "No re-embedding is needed; the spreadsheet is indexed and the TSV is ready."
        )
        canonical_chat = "Canonical chat table summary."

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-file-answer"}}
            yield {
                "type": "FILE_READY",
                "details": {
                    "file_id": "file-tsv",
                    "filename": "reagents.tsv",
                    "format": "tsv",
                    "download_url": "/api/files/file-tsv/download",
                    "formatter_node_id": "n2",
                    "source_node_id": "n1",
                    "source_node_ids": ["n1"],
                },
            }
            supervisor._flow_execution_state["completed_steps"].append(tsv_step)
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_tsv_formatter_specialist"},
            }
            if scenario == "closing_answer_failed":
                raise RuntimeError("PRIVATE_SENTINEL closing supervisor call failed")
            if scenario == "file_and_chat_output":
                yield {
                    "type": "CHAT_OUTPUT_READY",
                    "details": {
                        "output": canonical_chat,
                        "formatter_node_id": "n3",
                        "source_node_id": "n1",
                        "source_node_ids": ["n1"],
                    },
                }
                supervisor._flow_execution_state["completed_steps"].append(chat_step)
                yield {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": "ask_chat_output_formatter_specialist"},
                }
            yield {
                "type": "RUN_FINISHED",
                "data": {"response": supervisor_answer, "agents_used": ["TSV Formatter"]},
            }

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                document_id="doc-1" if scenario == "failed_after_file_and_run_finished" else None,
            )
        ]
        event_types = [event.get("type") for event in events]

        outcome = FlowRunOutcome()
        for event in events:
            flat_event = {"type": str(event.get("type") or ""), **(event.get("data") or {})}
            if "details" in event:
                flat_event["details"] = event["details"]
            outcome.observe(flat_event)

        if scenario == "file_only":
            assert "FLOW_ERROR" not in event_types
            assert "FILE_READY" in event_types
            assert "RUN_FINISHED" in event_types
            assert event_types.index("FILE_READY") < event_types.index("RUN_FINISHED")
            assert event_types.index("RUN_FINISHED") < event_types.index("FLOW_FINISHED")
            assert outcome.status == "completed"
            assert outcome.final_user_visible_text == supervisor_answer
            assert [e["type"] for e in outcome.events_for_persistence()] == [
                "FILE_READY",
                "RUN_FINISHED",
                "FLOW_FINISHED",
            ]
        elif scenario == "file_and_chat_output":
            assert "FLOW_ERROR" not in event_types
            assert "RUN_FINISHED" not in event_types
            assert outcome.status == "completed"
            assert outcome.final_user_visible_text == canonical_chat
            assert [e["type"] for e in outcome.events_for_persistence()] == [
                "FILE_READY",
                "CHAT_OUTPUT_READY",
                "FLOW_FINISHED",
            ]
        elif scenario == "late_budget_expired":
            assert "FILE_READY" in event_types
            assert "FLOW_ERROR" in event_types
            assert "RUN_FINISHED" not in event_types
            flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
            assert flow_finished["data"]["status"] == "failed"
            assert flow_finished["data"]["output_status"] == "partial"
            assert outcome.status == "failed"
            assert outcome.final_user_visible_text is None
            assert any(e["type"] == "FILE_READY" for e in outcome.events_for_persistence())
            assert all(e["type"] != "RUN_FINISHED" for e in outcome.events_for_persistence())
        elif scenario == "closing_answer_failed":
            assert "FILE_READY" in event_types
            assert "FLOW_ERROR" in event_types
            assert "RUN_FINISHED" not in event_types
            flow_error = next(e for e in events if e.get("type") == "FLOW_ERROR")
            assert flow_error["details"]["reason"] == "closing_answer_failed"
            flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
            assert flow_finished["data"]["status"] == "failed"
            assert flow_finished["data"]["output_status"] == "partial"
            assert outcome.status == "failed"
            assert outcome.failure_already_reported is True
            assert len(runtime_reports) == 1
            assert runtime_reports[0]["tags"]["flow_failure_type"] == "RuntimeError"
            assert "PRIVATE_SENTINEL" not in repr(runtime_reports)
            assert "PRIVATE_SENTINEL" not in caplog.text
            assert "PRIVATE_SENTINEL" not in json.dumps(events, default=str)
            assert outcome.final_user_visible_text is None
            assert any(e["type"] == "FILE_READY" for e in outcome.events_for_persistence())
            assert all(e["type"] != "RUN_FINISHED" for e in outcome.events_for_persistence())
        else:
            assert "FLOW_ERROR" in event_types
            assert "RUN_FINISHED" not in event_types
            assert outcome.status == "failed"
            assert outcome.final_user_visible_text is None
            assert all(e["type"] != "RUN_FINISHED" for e in outcome.events_for_persistence())

    @pytest.mark.asyncio
    async def test_surfaces_independent_terminal_specialist_text_with_file_output(
        self, monkeypatch
    ):
        flow = _make_output_attachment_flow(
            [
                _task_input_node(),
                _agent_node("extract", "pdf_extraction", step_goal="Extract rows"),
                _agent_node("priority", "paper_priority", step_goal="Prioritize paper"),
                _agent_node("csv", "csv_formatter", step_goal="Save CSV"),
            ],
            source_node_id="extract",
            output_node_id="csv",
        )
        extraction_step = {
            "step": 1,
            "node_id": "extract",
            "agent_id": "pdf_extraction",
            "agent_name": "PDF Extraction",
            "tool_name": "ask_pdf_extraction_specialist",
            "output": "Extracted one row.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        priority_step = {
            "step": 2,
            "node_id": "priority",
            "agent_id": "paper_priority",
            "agent_name": "Paper Priority",
            "tool_name": "ask_paper_priority_specialist",
            "output": "Priority: High — relevant tumor terms were found.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        formatter_step = {
            "step": 3,
            "node_id": "csv",
            "agent_id": "csv_formatter",
            "agent_name": "CSV Formatter",
            "tool_name": "ask_csv_formatter_specialist",
            "output": '{"file_id": "file-csv"}',
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            extraction_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_paper_priority_specialist",
                "ask_csv_formatter_specialist",
            ],
        )

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-mixed"}}
            supervisor._flow_execution_state["completed_steps"].append(priority_step)
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_paper_priority_specialist"},
            }
            yield {
                "type": "FILE_READY",
                "details": {
                    "file_id": "file-csv",
                    "filename": "tumor_terms.csv",
                    "formatter_node_id": "csv",
                    "source_node_id": "extract",
                    "source_node_ids": ["extract"],
                },
            }
            supervisor._flow_execution_state["completed_steps"].append(formatter_step)
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_csv_formatter_specialist"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        terminal_outputs = [
            event
            for event in events
            if event.get("type") in {"CHAT_OUTPUT_READY", "FILE_READY"}
        ]

        assert [event["type"] for event in terminal_outputs] == [
            "CHAT_OUTPUT_READY",
            "FILE_READY",
        ]
        assert terminal_outputs[0]["details"]["output"] == priority_step["output"]
        assert terminal_outputs[0]["details"]["specialist_node_id"] == "priority"
        assert terminal_outputs[1]["details"]["file_id"] == "file-csv"
        flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["output_status"] == "complete"
        assert flow_finished["data"]["output_count"] == 2
        assert [branch["status"] for branch in flow_finished["data"]["output_branches"]] == [
            "completed"
        ]

    @pytest.mark.asyncio
    async def test_independent_terminal_text_does_not_mask_missing_formatter_output(
        self, monkeypatch
    ):
        flow = _make_output_attachment_flow(
            [
                _task_input_node(),
                _agent_node("extract", "pdf_extraction", step_goal="Extract rows"),
                _agent_node("priority", "paper_priority", step_goal="Prioritize paper"),
                _agent_node("csv", "csv_formatter", step_goal="Save CSV"),
            ],
            source_node_id="extract",
            output_node_id="csv",
        )
        extraction_step = {
            "step": 1,
            "node_id": "extract",
            "agent_id": "pdf_extraction",
            "agent_name": "PDF Extraction",
            "tool_name": "ask_pdf_extraction_specialist",
            "output": "Extracted one row.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        priority_step = {
            "step": 2,
            "node_id": "priority",
            "agent_id": "paper_priority",
            "agent_name": "Paper Priority",
            "tool_name": "ask_paper_priority_specialist",
            "output": "Priority: High — relevant tumor terms were found.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        formatter_step = {
            "step": 3,
            "node_id": "csv",
            "agent_id": "csv_formatter",
            "agent_name": "CSV Formatter",
            "tool_name": "ask_csv_formatter_specialist",
            "output": "Unable to create CSV from the extracted rows.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            extraction_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_paper_priority_specialist",
                "ask_csv_formatter_specialist",
            ],
        )

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-missing-file"}}
            supervisor._flow_execution_state["completed_steps"].append(priority_step)
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_paper_priority_specialist"},
            }
            supervisor._flow_execution_state["completed_steps"].append(formatter_step)
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_csv_formatter_specialist"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]

        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "missing_formatter_outputs"
        flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert flow_finished["data"]["output_status"] == "none"

    @pytest.mark.asyncio
    async def test_preserves_multiple_file_outputs_and_reports_manifest(
        self, monkeypatch
    ):
        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("n1", "pdf_extraction", step_goal="Read document"),
            _agent_node("n2", "csv_formatter", step_goal="Save CSV"),
            _agent_node("n3", "json_formatter", step_goal="Save JSON"),
        ], source_node_id="n1", output_node_id=["n2", "n3"])
        pdf_step = {
            "step": 1,
            "agent_id": "pdf_extraction",
            "agent_name": "PDF Extraction",
            "tool_name": "ask_pdf_extraction_specialist",
            "output": "PDF specialist completed document access.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        formatter_steps = [
            {
                "step": 2,
                "node_id": "n2",
                "agent_id": "csv_formatter",
                "agent_name": "CSV Formatter",
                "tool_name": "ask_csv_formatter_specialist",
                "output": '{"file_id": "file-csv"}',
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
            {
                "step": 3,
                "node_id": "n3",
                "agent_id": "json_formatter",
                "agent_name": "JSON Formatter",
                "tool_name": "ask_json_formatter_specialist",
                "output": (
                    "Unable to create JSON because the bound extraction result "
                    "does not contain the requested source fields."
                ),
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
        ]
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            pdf_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_csv_formatter_specialist",
                "ask_json_formatter_specialist",
            ],
        )

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            for formatter_step, file_id, filename, formatter_node_id in zip(
                formatter_steps,
                ("file-csv", "file-json"),
                ("alleles.csv", "alleles.json"),
                ("n2", "n3"),
                strict=True,
            ):
                yield {
                    "type": "FILE_READY",
                    "details": {
                        "file_id": file_id,
                        "filename": filename,
                        "download_url": f"/api/files/{file_id}/download",
                        "formatter_node_id": formatter_node_id,
                        "source_node_id": "n1",
                    },
                }
                supervisor._flow_execution_state["completed_steps"].append(
                    formatter_step
                )
                yield {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": formatter_step["tool_name"]},
                }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        file_events = [event for event in events if event.get("type") == "FILE_READY"]
        assert [event["details"]["file_id"] for event in file_events] == [
            "file-csv",
            "file-json",
        ]
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["output_status"] == "complete"
        assert flow_finished["data"]["output_count"] == 2
        assert [output["file_id"] for output in flow_finished["data"]["outputs"]] == [
            "file-csv",
            "file-json",
        ]

        supervisor._flow_execution_state = _make_flow_execution_state(
            pdf_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_csv_formatter_specialist",
                "ask_json_formatter_specialist",
            ],
        )

        async def _fake_partial_run(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-2"}}
            yield {
                "type": "FILE_READY",
                "details": {
                    "file_id": "file-csv-only",
                    "filename": "alleles.csv",
                    "download_url": "/api/files/file-csv-only/download",
                    "formatter_node_id": "n2",
                    "source_node_id": "n1",
                },
            }
            for formatter_step in formatter_steps:
                supervisor._flow_execution_state["completed_steps"].append(
                    formatter_step
                )
                yield {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": formatter_step["tool_name"]},
                }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_partial_run,
        )
        partial_events = [
            event
            async for event in execute_flow(flow, user_id="u1", session_id="s2")
        ]
        partial_finished = next(
            event for event in partial_events if event.get("type") == "FLOW_FINISHED"
        )
        assert partial_finished["data"]["status"] == "completed"
        assert partial_finished["data"]["output_status"] == "partial"
        assert partial_finished["data"]["output_count"] == 1
        assert [
            branch["status"]
            for branch in partial_finished["data"]["output_branches"]
        ] == ["completed", "missing"]
        assert partial_finished["data"]["output_branches"][1]["failure_reason"] == (
            "Unable to create JSON because the bound extraction result does not "
            "contain the requested source fields."
        )
        assert any(
            event.get("details", {}).get("reason") == "partial_formatter_outputs"
            for event in partial_events
        )
        partial_warning = next(
            event
            for event in partial_events
            if event.get("details", {}).get("reason") == "partial_formatter_outputs"
        )
        assert partial_warning["details"]["output_branches"][0][
            "failure_reason"
        ].startswith("Unable to create JSON")

        supervisor._flow_execution_state = _make_flow_execution_state(
            pdf_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_csv_formatter_specialist",
                "ask_json_formatter_specialist",
            ],
        )

        async def _fake_cannot_complete_run(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-3"}}
            for formatter_step in formatter_steps:
                supervisor._flow_execution_state["completed_steps"].append(
                    formatter_step
                )
                yield {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": formatter_step["tool_name"]},
                }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_cannot_complete_run,
        )
        cannot_complete_events = [
            event
            async for event in execute_flow(flow, user_id="u1", session_id="s3")
        ]
        formatter_error = next(
            event
            for event in cannot_complete_events
            if event.get("details", {}).get("reason") == "missing_formatter_outputs"
        )
        assert formatter_error["details"]["message"].startswith(
            "Formatter could not create an output: Unable to create JSON"
        )
        cannot_complete_finished = next(
            event
            for event in cannot_complete_events
            if event.get("type") == "FLOW_FINISHED"
        )
        assert cannot_complete_finished["data"]["status"] == "failed"
        assert cannot_complete_finished["data"]["failure_reason"].startswith(
            "Formatter could not create an output: Unable to create JSON"
        )
        # An unreported formatter failure keeps the terminal-outcome report.
        assert "error_type" not in formatter_error["details"]

    @pytest.mark.asyncio
    async def test_reported_chat_delivery_failure_is_not_reported_again(self, monkeypatch):
        from src.lib.flows.outcome import FORMATTER_OUTPUT_FAILURE_REPORTED, FlowRunOutcome

        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("n1", "pdf_extraction", step_goal="Read document"),
            _agent_node("n2", "chat_output_formatter", step_goal="Show table"),
        ], source_node_id="n1", output_node_id="n2")
        pdf_step = {
            "step": 1,
            "agent_id": "pdf_extraction",
            "agent_name": "PDF Extraction",
            "tool_name": "ask_pdf_extraction_specialist",
            "output": "PDF specialist completed document access.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        chat_step = {
            "step": 2,
            "node_id": "n2",
            "agent_id": "chat_output_formatter",
            "agent_name": "Chat Output",
            "tool_name": "ask_chat_output_formatter_specialist",
            "output": json.dumps({
                "status": "cannot_complete",
                "delivered": False,
                "code": "operational_ceiling_exceeded",
                "reason": "The projection matched 12000 rows, above the operational ceiling of 10000 rows.",
                "failure_reported": True,
            }),
            "formatter_failure_reported": True,
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            pdf_step,
            ordered_tool_names=["ask_pdf_extraction_specialist", "ask_chat_output_formatter_specialist"],
        )
        monkeypatch.setattr("src.lib.flows.executor.create_flow_supervisor", lambda **_kwargs: supervisor)
        monkeypatch.setattr("src.lib.flows.executor.build_flow_prompt", lambda *_args, **_kwargs: "run flow")

        async def _fake_run(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-chat"}}
            supervisor._flow_execution_state["completed_steps"].append(chat_step)
            yield {"type": "TOOL_COMPLETE", "details": {"toolName": chat_step["tool_name"]}}
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", _fake_run)
        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s4")]

        assert not any(event.get("type") == "CHAT_OUTPUT_READY" for event in events)
        flow_error = next(
            event for event in events
            if event.get("details", {}).get("reason") == "missing_formatter_outputs"
        )
        assert flow_error["details"]["error_type"] == FORMATTER_OUTPUT_FAILURE_REPORTED
        assert flow_error["details"]["output_branches"][0]["failure_reported"] is True
        finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert finished["data"]["status"] == "failed"
        assert "operational ceiling of 10000 rows" in finished["data"]["failure_reason"]
        outcome = FlowRunOutcome()
        outcome.observe(flow_error)
        outcome.observe({"type": "FLOW_FINISHED", **finished["data"]})
        assert outcome.status == "failed"
        assert outcome.failure_already_reported is True

    @pytest.mark.parametrize(
        "drain_error_timing",
        [None, "post-output", "pre-output", "early-close", "budget", "pdf"],
        ids=[
            "clean-drain",
            "failed-drain",
            "pre-output-failure",
            "early-close",
            "budget-exhausted",
            "pdf-read-failed",
        ],
    )
    @pytest.mark.parametrize(
        "langfuse_enabled",
        [False, True],
        ids=["without-langfuse", "with-langfuse"],
    )
    @pytest.mark.asyncio
    async def test_formatter_and_handoff_events_complete_before_terminal_output(
        self, monkeypatch, drain_error_timing, langfuse_enabled
    ):
        """Future handoff state must not overtake its runner completion event."""

        flow = _make_output_attachment_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node(
                "n2",
                "chat_output_formatter",
                step_goal="Summarize findings",
            ),
            _agent_node("n3", "curation_handoff", step_goal="Prepare review sessions"),
        ], source_node_id="n1", output_node_id="n2")
        gene_step = _make_completed_step(
            agent_id="gene",
            agent_name="Gene",
            tool_name="ask_gene_specialist",
            step=1,
            adapter_key="gene",
            payload=_structured_step_output("TP53", actor="gene", destination="gene"),
        )
        # The chat step returns only a compact receipt to the supervisor; the
        # application-held rendering is the single CHAT_OUTPUT_READY source.
        chat_step = {
            "step": 2,
            "node_id": "n2",
            "agent_id": "chat_output_formatter",
            "agent_name": "Chat Output",
            "tool_name": "ask_chat_output_specialist",
            "output": json.dumps(
                {"status": "ok", "delivered": True, "chat_output_id": "chat-output-1"}
            ),
            "projected_chat_output": "Found one supported gene.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        handoff_step = {
            "step": 3,
            "agent_id": "curation_handoff",
            "agent_name": "Curation Handoff",
            "tool_name": "ask_curation_handoff_specialist",
            "output": json.dumps(
                {"review_session_ids": ["session-gene"], "adapter_keys": ["gene"]}
            ),
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        supervisor = SimpleNamespace(
            name="Flow Supervisor",
            model="gpt-5",
            tools=[],
            output_type=None,
            _flow_unavailable_steps=[],
            _flow_execution_state=_make_flow_execution_state(
                gene_step,
                chat_step,
                ordered_tool_names=[
                    "ask_gene_specialist",
                    "ask_chat_output_specialist",
                    "ask_curation_handoff_specialist",
                ],
            ),
        )
        persisted_requests = []
        reported_drain_errors = []

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(
                hierarchy=None,
                section_count=lambda: 0,
            )),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.report_runtime_exception",
            lambda exc, **kwargs: reported_drain_errors.append((exc, kwargs)),
        )

        runner = importlib.import_module("src.lib.openai_agents.runner")

        def _sdk_tool_event(item_type, *, tool_name=None, output=None, call_id):
            raw_item = SimpleNamespace(call_id=call_id)
            if tool_name is not None:
                raw_item.arguments = "{}"
            return SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(
                    type=item_type,
                    name=tool_name,
                    output=output,
                    raw_item=raw_item,
                ),
            )

        sdk_events = [
            _sdk_tool_event(
                "tool_call_item",
                tool_name="ask_chat_output_specialist",
                call_id="chat-call",
            ),
            _sdk_tool_event(
                "tool_call_output_item",
                output=chat_step["output"],
                call_id="chat-call",
            ),
            _sdk_tool_event(
                "tool_call_item",
                tool_name="ask_curation_handoff_specialist",
                call_id="handoff-call",
            ),
            _sdk_tool_event(
                "tool_call_output_item",
                output=handoff_step["output"],
                call_id="handoff-call",
            ),
        ]
        lifecycle_order = []

        class _FakeSdkRunResult:
            final_output = "should not leak"

            async def stream_events(self):
                if drain_error_timing == "pre-output":
                    raise RuntimeError("pre-output supervisor failure")
                for sdk_event in sdk_events:
                    yield sdk_event
                if drain_error_timing == "budget":
                    from src.lib.openai_agents.provider_usage import BenchmarkInvocationBudgetExceeded
                    raise BenchmarkInvocationBudgetExceeded(1, 1)
                if drain_error_timing == "pdf":
                    from agr_ai_curation_runtime.document_errors import DocumentReadError
                    raise RuntimeError("sensitive SDK wrapper") from DocumentReadError(tool_name="read_chunk")
                if drain_error_timing == "post-output":
                    raise RuntimeError("post-output supervisor failure")
                lifecycle_order.append("sdk_stream_drained")

        class _FakeProvider:
            async def aclose(self):
                lifecycle_order.append("provider_closed")

        class _FakeClient:
            async def close(self):
                lifecycle_order.append("client_closed")

        def _fake_sdk_run_streamed(*_args, **_kwargs):
            # The SDK may finish both calls before execute_flow consumes either
            # TOOL_COMPLETE translated by the production runner.
            supervisor._flow_execution_state["completed_steps"].append(handoff_step)
            supervisor._flow_execution_state["curation_handoff"] = {
                "review_session_ids": ["session-gene"],
                "adapter_keys": ["gene"],
            }
            return _FakeSdkRunResult()

        class _FakeRootSpan:
            trace_id = "trace-langfuse"
            id = "span-langfuse"

            def update(self, **_kwargs):
                return None

            def set_trace_io(self, **_kwargs):
                return None

        class _FakeContextManager:
            def __init__(self, value=None):
                self.value = value

            def __enter__(self):
                return self.value

            def __exit__(self, _exc_type, _exc, _tb):
                return None

        class _FakeLangfuse:
            def start_as_current_observation(self, **_kwargs):
                return _FakeContextManager(_FakeRootSpan())

        monkeypatch.setattr(
            runner,
            "get_langfuse",
            lambda: _FakeLangfuse() if langfuse_enabled else None,
        )
        monkeypatch.setattr(
            runner,
            "propagate_attributes",
            lambda **_kwargs: _FakeContextManager(),
        )
        monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)
        monkeypatch.setattr(runner, "flush_langfuse", lambda: None)
        monkeypatch.setattr(runner, "provider_context_preflight", lambda **_kwargs: None)
        monkeypatch.setattr(runner, "commit_pending_prompts", lambda _agent: None)
        monkeypatch.setattr(runner, "write_stream_event", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            runner,
            "write_extraction_trace_event",
            lambda **event: event,
        )
        monkeypatch.setattr(runner, "_log_used_prompts_to_db", lambda **_kwargs: 0)
        monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", _FakeClient)
        monkeypatch.setattr(
            runner,
            "_build_request_openai_provider",
            lambda _client: _FakeProvider(),
        )
        monkeypatch.setattr(
            runner,
            "_build_agents_run_config",
            lambda **kwargs: SDKRunConfig(),
        )
        monkeypatch.setattr(runner, "get_collected_events", lambda: [])
        monkeypatch.setattr(runner.Runner, "run_streamed", _fake_sdk_run_streamed)

        flow_events = _executor_module().execute_flow(
            flow,
            user_id="u1",
            session_id="s1",
            document_id="doc-1",
        )
        if drain_error_timing == "early-close":
            while True:
                event = await anext(flow_events)
                if event.get("type") == "TOOL_COMPLETE":
                    break
            await flow_events.aclose()
            assert lifecycle_order[-2:] == ["provider_closed", "client_closed"]
            assert lifecycle_order.count("provider_closed") == 1
            assert lifecycle_order.count("client_closed") == 1
            assert reported_drain_errors == []
            assert persisted_requests == []
            return

        if drain_error_timing == "pre-output":
            with pytest.raises(RuntimeError, match="pre-output supervisor failure"):
                _ = [event async for event in flow_events]
            assert lifecycle_order == ["provider_closed", "client_closed"]
            assert reported_drain_errors == []
            assert persisted_requests == []
            return

        if drain_error_timing == "budget":
            from src.lib.openai_agents.provider_usage import BenchmarkInvocationBudgetExceeded
            events = []
            with pytest.raises(BenchmarkInvocationBudgetExceeded):
                async for event in flow_events:
                    events.append(event)
            assert not any(event.get("type") == "FLOW_FINISHED" for event in events)
            assert persisted_requests == []
            assert reported_drain_errors == []
            return

        if drain_error_timing == "pdf":
            from src.lib.openai_agents.curator_errors import classify_failure
            events = []
            with pytest.raises(RuntimeError, match="sensitive SDK wrapper") as raised:
                async for event in flow_events:
                    events.append(event)
            failure = classify_failure(raised.value)
            assert failure.category == "pdf_read_failed"
            assert "sensitive" not in failure.message
            assert not any(event.get("type") in {
                "FLOW_FINISHED", "CHAT_OUTPUT_READY", "CURATION_HANDOFF_READY",
            } for event in events)
            assert persisted_requests == []
            assert reported_drain_errors == []
            assert lifecycle_order == ["provider_closed", "client_closed"]
            return

        events = [event async for event in flow_events]
        event_types = [event.get("type") for event in events]

        assert "FLOW_ERROR" not in event_types
        assert event_types.count("TOOL_COMPLETE") == 2
        tool_completions = [
            event for event in events if event.get("type") == "TOOL_COMPLETE"
        ]
        assert [event["details"]["toolName"] for event in tool_completions] == [
            "ask_chat_output_specialist",
            "ask_curation_handoff_specialist",
        ]
        assert all(event["details"]["success"] is True for event in tool_completions)
        assert event_types.count("CHAT_OUTPUT_READY") == 1
        assert event_types.count("CURATION_HANDOFF_READY") == 1
        handoff_complete_index = max(
            index
            for index, event in enumerate(events)
            if event.get("type") == "TOOL_COMPLETE"
        )
        assert handoff_complete_index < event_types.index("CHAT_OUTPUT_READY")
        assert event_types.index("CHAT_OUTPUT_READY") < event_types.index(
            "CURATION_HANDOFF_READY"
        )
        assert event_types.index("CURATION_HANDOFF_READY") < event_types.index(
            "FLOW_FINISHED"
        )
        assert "RUN_FINISHED" not in event_types
        expected_lifecycle_order = ["provider_closed", "client_closed"]
        if drain_error_timing is None:
            expected_lifecycle_order.insert(0, "sdk_stream_drained")
            assert reported_drain_errors == []
        else:
            assert len(reported_drain_errors) == 1
            reported_error, report_kwargs = reported_drain_errors[0]
            assert str(reported_error) == "post-output supervisor failure"
            assert report_kwargs["component"] == "flow_executor"
            assert report_kwargs["operation"] == "post_terminal_runner_drain_failed"
            assert report_kwargs["context"] == {
                "document_id": "doc-1",
                "session_id": "s1",
                "trace_id": report_kwargs["context"]["trace_id"],
                "flow_run_id": report_kwargs["context"]["flow_run_id"],
                "flow_id": str(flow.id),
            }
            assert report_kwargs["context"]["trace_id"]
            assert report_kwargs["context"]["flow_run_id"]
        assert lifecycle_order == expected_lifecycle_order
        chat_ready = next(e for e in events if e.get("type") == "CHAT_OUTPUT_READY")
        assert chat_ready["details"]["output"] == "Found one supported gene."
        assert chat_ready["details"]["formatter_node_id"] == "n2"
        assert not any(
            "chat-output-1" in json.dumps(event, default=str)
            for event in events
            if event.get("type") == "CHAT_OUTPUT_READY"
        )
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["review_session_ids"] == ["session-gene"]
        assert len(persisted_requests) == 1
        assert persisted_requests[0].agent_key == "gene"

    @pytest.mark.asyncio
    async def test_preserves_two_production_chat_formatter_branches(
        self, monkeypatch
    ):
        flow = _make_output_attachment_flow(
            [
                _task_input_node(),
                _agent_node("pdf", "pdf_extraction", step_goal="Read document"),
                _agent_node("chat-a", "chat_output_formatter"),
                _agent_node("chat-b", "chat_output_formatter"),
            ],
            source_node_id="pdf",
            output_node_id=["chat-a", "chat-b"],
        )
        pdf_step = {
            "step": 1,
            "node_id": "pdf",
            "agent_id": "pdf_extraction",
            "agent_name": "PDF Extraction",
            "tool_name": "ask_pdf_extraction_specialist",
            "output": "Document read.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
        }
        chat_steps = [
            {
                "step": 2,
                "node_id": "chat-a",
                "agent_id": "chat_output_formatter",
                "agent_name": "Chat Output A",
                "tool_name": "ask_chat_output_formatter_specialist",
                "output": "Allele summary",
                "projected_chat_output": "Allele summary",
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
            {
                "step": 3,
                "node_id": "chat-b",
                "agent_id": "chat_output_formatter",
                "agent_name": "Chat Output B",
                "tool_name": "ask_chat_output_formatter_specialist_step_3",
                "output": "Gene summary",
                "projected_chat_output": "Gene summary",
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
            },
        ]
        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            pdf_step,
            ordered_tool_names=[
                "ask_pdf_extraction_specialist",
                "ask_chat_output_formatter_specialist",
                "ask_chat_output_formatter_specialist_step_3",
            ],
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-chat"}}
            for chat_step in chat_steps:
                supervisor._flow_execution_state["completed_steps"].append(chat_step)
                yield {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": chat_step["tool_name"]},
                }
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [event async for event in execute_flow(flow, user_id="u1", session_id="s1")]
        chat_events = [
            event for event in events if event.get("type") == "CHAT_OUTPUT_READY"
        ]
        assert [event["details"]["output"] for event in chat_events] == [
            "Allele summary",
            "Gene summary",
        ]
        assert [event["details"]["formatter_node_id"] for event in chat_events] == [
            "chat-a",
            "chat-b",
        ]
        flow_finished = next(
            event for event in events if event.get("type") == "FLOW_FINISHED"
        )
        assert flow_finished["data"]["output_status"] == "complete"
        assert flow_finished["data"]["output_count"] == 2

    @pytest.mark.asyncio
    async def test_fails_when_expected_extraction_step_has_no_candidate(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])
        completed_step = {
            "step": 1,
            "agent_id": "gene",
            "agent_name": "Gene",
            "tool_name": "ask_gene_specialist",
            "output": "Finalized one extraction through builder tools.",
            "output_preview": "Finalized one extraction through builder tools.",
            "candidate": None,
            "evidence_records": [],
            "evidence_count": 0,
            "extraction_handoff_audit": _make_extraction_handoff_audit(
                step=1,
                tool_name="ask_gene_specialist",
                agent_id="gene",
                agent_name="Gene",
                adapter_key="gene",
                candidate_built=False,
                candidate_reject_reason="internal_payload_missing",
                evidence_count=0,
                internal_payload_found=False,
            ),
        }

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            lambda *_args, **_kwargs: pytest.fail(
                "missing extraction handoff must fail before persistence"
            ),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                document_id="doc-1",
            )
        ]
        event_types = [event.get("type") for event in events]

        assert "FLOW_ERROR" in event_types
        assert "CHAT_OUTPUT_READY" not in event_types
        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "missing_expected_extraction_output"
        assert flow_error["details"]["extraction_handoff_failures"][0]["reason"] == (
            "internal_payload_missing"
        )
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert "internal_payload_missing" in (flow_finished["data"]["failure_reason"] or "")
        assert flow_finished["data"]["extraction_handoff_audits"][0]["candidateBuilt"] is False

    @pytest.mark.asyncio
    async def test_fails_when_required_extraction_persistence_returns_no_records(
        self, monkeypatch
    ):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
        ])
        runtime_reports = []
        evidence_record = _make_evidence_record(
            "TP53",
            verified_quote="TP53 expression increased.",
            chunk_id="chunk-tp53",
        )
        completed_step = _make_completed_step(
            agent_id="gene",
            agent_name="Gene",
            tool_name="ask_gene_specialist",
            step=1,
            adapter_key="gene",
            payload=_structured_step_output(
                "TP53",
                actor="gene",
                destination="gene",
                evidence_records=[evidence_record],
            ),
            evidence_records=[evidence_record],
        )
        completed_step["extraction_handoff_audit"] = _make_extraction_handoff_audit(
            step=1,
            tool_name="ask_gene_specialist",
            agent_id="gene",
            agent_name="Gene",
            adapter_key="gene",
            evidence_count=1,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            lambda _requests: [],
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.report_runtime_exception",
            lambda exc, **kwargs: runtime_reports.append((exc, kwargs)),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                document_id="doc-1",
            )
        ]

        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "extraction_persistence_empty_result"
        flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        finished_audit = flow_finished["data"]["extraction_handoff_audits"][0]
        assert finished_audit["persistenceAttempted"] is True
        assert finished_audit["persistenceStatus"] == "failed"
        assert finished_audit["persistedResultCount"] == 0
        assert len(runtime_reports) == 1
        reported_exc, report_kwargs = runtime_reports[0]
        assert isinstance(reported_exc, RuntimeError)
        assert report_kwargs["component"] == "flow_executor"
        assert report_kwargs["operation"] == "extraction_persistence_empty_result"
        context = report_kwargs["context"]
        assert UUID(context.pop("flow_run_id"))
        assert context == {
            "document_id": "doc-1",
            "session_id": "s1",
            "trace_id": "trace-1",
            "candidate_count": 1,
            "extraction_output_required": True,
            "persisted_count": 0,
        }

    @pytest.mark.asyncio
    async def test_fails_when_required_extraction_persistence_returns_partial_records(
        self, monkeypatch
    ):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "allele", step_goal="Extract alleles"),
        ])
        completed_gene_step = _make_completed_step(
            agent_id="gene",
            agent_name="Gene",
            tool_name="ask_gene_specialist",
            step=1,
            adapter_key="gene",
            payload=_structured_step_output("TP53", actor="gene", destination="gene"),
        )
        completed_allele_step = _make_completed_step(
            agent_id="allele",
            agent_name="Allele",
            tool_name="ask_allele_specialist",
            step=2,
            adapter_key="allele",
            payload=_structured_step_output("notch", actor="allele", destination="allele"),
        )
        completed_gene_step["extraction_handoff_audit"] = _make_extraction_handoff_audit(
            step=1,
            tool_name="ask_gene_specialist",
            agent_id="gene",
            agent_name="Gene",
            adapter_key="gene",
        )
        completed_allele_step["extraction_handoff_audit"] = _make_extraction_handoff_audit(
            step=2,
            tool_name="ask_allele_specialist",
            agent_id="allele",
            agent_name="Allele",
            adapter_key="allele",
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            completed_gene_step,
            completed_allele_step,
        )
        runtime_reports = []

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )

        def _persist_first_only(requests):
            return _recording_persist_idempotent_extraction_results([])(requests[:1])

        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _persist_first_only,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.report_runtime_exception",
            lambda exc, **kwargs: runtime_reports.append((exc, kwargs)),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                document_id="doc-1",
            )
        ]

        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "extraction_persistence_partial_result"
        assert flow_error["details"]["persisted_count"] == 1
        assert flow_error["details"]["candidate_count"] == 2
        flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert len(runtime_reports) == 1
        reported_exc, report_kwargs = runtime_reports[0]
        assert isinstance(reported_exc, RuntimeError)
        assert report_kwargs["component"] == "flow_executor"
        assert report_kwargs["operation"] == "extraction_persistence_partial_result"
        context = report_kwargs["context"]
        assert UUID(context.pop("flow_run_id"))
        assert context == {
            "document_id": "doc-1",
            "session_id": "s1",
            "trace_id": "trace-1",
            "candidate_count": 2,
            "extraction_output_required": True,
            "persisted_count": 1,
        }

    @pytest.mark.asyncio
    async def test_marks_completed_on_curation_handoff_ready_and_preserves_extraction_refs(
        self, monkeypatch
    ):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "curation_handoff", step_goal="Prepare review sessions"),
        ])
        flow.flow_definition["version"] = "1.1"
        completed_gene_step = _make_completed_step(
            agent_id="gene",
            agent_name="Gene",
            tool_name="ask_gene_specialist",
            step=1,
            adapter_key="gene",
            payload=_structured_step_output("TP53", actor="gene", destination="gene"),
        )
        completed_handoff_step = _make_completed_step(
            agent_id="curation_handoff",
            agent_name="Curation Handoff",
            tool_name="ask_curation_handoff_specialist",
            step=2,
            adapter_key="gene",
            payload={"review_session_ids": ["session-gene"], "adapter_keys": ["gene"]},
        )
        completed_handoff_step.pop("candidate", None)
        persisted_requests = []

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            completed_gene_step,
            completed_handoff_step,
            ordered_tool_names=[
                "ask_gene_specialist",
                "ask_curation_handoff_specialist",
            ],
        )
        supervisor._flow_execution_state["curation_handoff"] = {
            "review_session_ids": ["session-gene"],
            "adapter_keys": ["gene"],
        }

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_curation_handoff_specialist"},
            }
            yield {"type": "RUN_FINISHED", "data": {"response": "should not leak"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                document_id="doc-1",
            )
        ]
        event_types = [event.get("type") for event in events]

        assert "CURATION_HANDOFF_READY" in event_types
        assert "RUN_FINISHED" in event_types
        assert "FLOW_ERROR" not in event_types
        assert event_types.index("RUN_FINISHED") < event_types.index(
            "CURATION_HANDOFF_READY"
        )
        assert event_types.index("CURATION_HANDOFF_READY") < event_types.index(
            "FLOW_FINISHED"
        )

        handoff_ready = next(
            event for event in events if event.get("type") == "CURATION_HANDOFF_READY"
        )
        assert handoff_ready["details"] == {
            "review_session_ids": ["session-gene"],
            "adapter_keys": ["gene"],
            "document_id": "doc-1",
        }

        flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "completed"
        assert flow_finished["data"]["review_session_ids"] == ["session-gene"]
        result_id = "11111111-1111-1111-1111-000000000001"
        assert flow_finished["data"]["extraction_result_ids"] == [result_id]
        assert flow_finished["data"]["extraction_result_refs"] == [
            {
                "result_ref": f"extraction-result:{result_id}",
                "extraction_result_id": result_id,
                "adapter_key": "gene",
                "agent_key": "gene",
                "candidate_count": 1,
                "trace_id": "trace-1",
            }
        ]
        assert len(persisted_requests) == 1
        assert persisted_requests[0].agent_key == "gene"

    @pytest.mark.asyncio
    async def test_later_run_error_suppresses_curation_handoff_ready(
        self, monkeypatch
    ):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", step_goal="Extract genes"),
            _agent_node("n2", "curation_handoff", step_goal="Prepare review sessions"),
        ])
        completed_gene_step = _make_completed_step(
            agent_id="gene",
            agent_name="Gene",
            tool_name="ask_gene_specialist",
            step=1,
            adapter_key="gene",
            payload=_structured_step_output("TP53", actor="gene", destination="gene"),
        )
        completed_handoff_step = _make_completed_step(
            agent_id="curation_handoff",
            agent_name="Curation Handoff",
            tool_name="ask_curation_handoff_specialist",
            step=2,
            adapter_key="gene",
            payload={"review_session_ids": ["session-gene"], "adapter_keys": ["gene"]},
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(
            completed_gene_step,
            completed_handoff_step,
            ordered_tool_names=[
                "ask_gene_specialist",
                "ask_curation_handoff_specialist",
            ],
        )
        supervisor._flow_execution_state["curation_handoff"] = {
            "review_session_ids": ["session-gene"],
            "adapter_keys": ["gene"],
        }

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            lambda *_args, **_kwargs: pytest.fail(
                "curation handoff should suppress fallback extraction persistence"
            ),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_curation_handoff_specialist"},
            }
            yield {
                "type": "RUN_ERROR",
                "data": {"message": "terminal step failed after handoff"},
            }

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                document_id="doc-1",
            )
        ]
        event_types = [event.get("type") for event in events]

        assert "CURATION_HANDOFF_READY" not in event_types
        assert "RUN_ERROR" in event_types
        assert "FLOW_ERROR" in event_types
        flow_error = next(event for event in events if event.get("type") == "FLOW_ERROR")
        assert flow_error["details"]["reason"] == "run_error"
        assert "terminal step failed after handoff" in flow_error["details"]["message"]

        flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert flow_finished["data"]["failure_reason"] == "terminal step failed after handoff"
        assert flow_finished["data"]["review_session_ids"] == ["session-gene"]

    @pytest.mark.asyncio
    async def test_emits_flow_step_evidence_and_generates_flow_run_id(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        persisted_requests = []
        evidence_record = _make_evidence_record(
            "TP53",
            verified_quote="TP53 expression increased.",
            chunk_id="chunk-tp53",
        )
        payload = _structured_step_output(
            "TP53",
            evidence_records=[evidence_record],
        )
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
            evidence_records=[evidence_record],
        )
        completed_step["extraction_handoff_audit"] = {
            "step": 1,
            "toolName": "ask_gene_expression_specialist",
            "agentId": "gene-expression",
            "agentName": "Gene Expression",
            "candidateExpected": True,
            "candidateExpectedFrom": ["catalog_curation_metadata"],
            "curationAdapterKey": "gene_expression",
            "internalEventEmitted": True,
            "internalEventMatchedTool": True,
            "internalEventFoundByFlow": True,
            "internalPayloadFound": True,
            "internalPayloadSource": "live_events",
            "internalEventSources": ["live_events"],
            "internalEventToolNames": ["ask_gene_expression_specialist"],
            "builderFinalizationSeen": True,
            "candidateBuilt": True,
            "candidateRejectReason": None,
            "adapterKeyResolved": True,
            "evidenceCount": 1,
            "persistenceAttempted": False,
            "persistedResultCount": None,
        }

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.uuid4",
            lambda: UUID("00000000-0000-0000-0000-000000000123"),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "FLOW_EXTRACTION_HANDOFF_AUDIT",
                "data": {
                    **completed_step["extraction_handoff_audit"],
                    "flow_run_id": "00000000-0000-0000-0000-000000000123",
                },
            }
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
            )
        ]

        flow_started = next(e for e in events if e.get("type") == "FLOW_STARTED")
        live_handoff_audit = next(
            e
            for e in events
            if e.get("type") == "FLOW_EXTRACTION_HANDOFF_AUDIT"
        )
        flow_step_evidence = next(e for e in events if e.get("type") == "FLOW_STEP_EVIDENCE")
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")

        assert flow_started["data"]["flow_run_id"] == "00000000-0000-0000-0000-000000000123"
        assert live_handoff_audit["data"]["toolName"] == "ask_gene_expression_specialist"
        assert live_handoff_audit["data"]["persistenceAttempted"] is False
        assert live_handoff_audit["data"]["persistedResultCount"] is None
        assert flow_step_evidence["data"]["flow_run_id"] == "00000000-0000-0000-0000-000000000123"
        assert flow_step_evidence["data"]["step"] == 1
        assert flow_step_evidence["data"]["evidence_count"] == 1
        assert flow_step_evidence["data"]["total_evidence_records"] == 1
        assert flow_step_evidence["data"]["evidence_records"][0]["entity"] == "TP53"
        assert flow_step_evidence["data"]["evidence_preview"][0]["entity"] == "TP53"
        assert flow_finished["data"]["flow_run_id"] == "00000000-0000-0000-0000-000000000123"
        assert flow_finished["data"]["document_id"] == "doc-1"
        assert flow_finished["data"]["origin_session_id"] == "flow-session-1"
        assert flow_finished["data"]["total_evidence_records"] == 1
        assert flow_finished["data"]["step_evidence_counts"] == {"1": 1}
        assert flow_finished["data"]["adapter_keys"] == ["gene_expression"]
        assert len(flow_finished["data"]["extraction_handoff_audits"]) == 1
        finished_audit = flow_finished["data"]["extraction_handoff_audits"][0]
        assert finished_audit["toolName"] == "ask_gene_expression_specialist"
        assert finished_audit["internalPayloadFound"] is True
        assert finished_audit["candidateBuilt"] is True
        assert finished_audit["persistenceAttempted"] is True
        assert finished_audit["persistenceStatus"] == "success"
        assert finished_audit["persistedResultCount"] == 1
        assert len(persisted_requests) == 1
        assert persisted_requests[0].flow_run_id == "00000000-0000-0000-0000-000000000123"

    @pytest.mark.asyncio
    async def test_failed_extraction_persistence_updates_handoff_audit(self, monkeypatch, caplog):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        runtime_reports = []
        evidence_record = _make_evidence_record(
            "TP53",
            verified_quote="TP53 expression increased.",
            chunk_id="chunk-tp53",
        )
        payload = _structured_step_output(
            "TP53",
            evidence_records=[evidence_record],
        )
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
            evidence_records=[evidence_record],
        )
        completed_step["extraction_handoff_audit"] = _make_extraction_handoff_audit(
            step=1,
            tool_name="ask_gene_expression_specialist",
            agent_id="gene-expression",
            agent_name="Gene Expression",
            adapter_key="gene_expression",
            evidence_count=1,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )

        def _raise_persistence_error(_requests):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _raise_persistence_error,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.report_runtime_exception",
            lambda exc, **kwargs: runtime_reports.append((exc, kwargs)),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )
        caplog.set_level(logging.WARNING, logger="src.lib.flows.executor")

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
            )
        ]

        flow_error = next(e for e in events if e.get("type") == "FLOW_ERROR")
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")

        assert flow_error["details"]["reason"] == "extraction_persistence_failed"
        assert flow_finished["data"]["status"] == "failed"
        finished_audit = flow_finished["data"]["extraction_handoff_audits"][0]
        assert finished_audit["persistenceAttempted"] is True
        assert finished_audit["persistenceStatus"] == "failed"
        assert finished_audit["persistedResultCount"] == 0
        assert "db unavailable" in finished_audit["persistenceErrorReason"]
        matching_records = [
            record
            for record in caplog.records
            if "Extraction persistence failed" in record.getMessage()
        ]
        assert len(matching_records) == 1
        assert matching_records[0].exc_info is None
        assert len(runtime_reports) == 1
        reported_exc, report_kwargs = runtime_reports[0]
        assert isinstance(reported_exc, RuntimeError)
        assert str(reported_exc) == "db unavailable"
        assert report_kwargs["component"] == "flow_executor"
        assert report_kwargs["operation"] == "extraction_persistence_failed"
        context = report_kwargs["context"]
        assert UUID(context.pop("flow_run_id"))
        assert context == {
            "document_id": "doc-1",
            "session_id": "flow-session-1",
            "trace_id": "trace-1",
            "candidate_count": 1,
            "extraction_output_required": True,
        }


    @pytest.mark.asyncio
    async def test_execute_flow_forwards_streamed_lookup_events_once_with_validation_findings(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        payload = _structured_step_output("TP53")
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
        )
        completed_step["validation_findings"] = [
            {
                "finding_id": "finding-1",
                "status": "resolved",
                "message": "Runtime validator resolved the gene.",
            }
        ]
        streamed_lookups = [
            {
                "type": event_type,
                "details": {"toolName": "domain_validator_lookup", "isSpecialistInternal": True},
            }
            for event_type in ("TOOL_START", "TOOL_COMPLETE")
        ]

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            for event in streamed_lookups:
                yield event
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
            )
        ]

        lookup_events = [
            event
            for event in events
            if (event.get("details") or {}).get("toolName") == "domain_validator_lookup"
        ]

        assert lookup_events == streamed_lookups

    @pytest.mark.asyncio
    async def test_flow_step_evidence_event_caps_preview_but_preserves_raw_count(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        evidence_records = [
            _make_evidence_record(
                f"GENE-{index}",
                verified_quote=f"Quote {index}",
                chunk_id=f"chunk-{index}",
            )
            for index in range(12)
        ]
        payload = _structured_step_output(
            "GENE-0",
            evidence_records=evidence_records,
        )
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
            evidence_records=evidence_records,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
            )
        ]

        flow_step_evidence = next(e for e in events if e.get("type") == "FLOW_STEP_EVIDENCE")

        assert flow_step_evidence["data"]["evidence_count"] == 12
        assert len(flow_step_evidence["data"]["evidence_preview"]) == 10
        assert len(flow_step_evidence["data"]["evidence_records"]) == 10

    @pytest.mark.asyncio
    async def test_persists_extraction_envelopes_after_success(self, monkeypatch):
        executor = _executor_module()
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        persisted_requests = []
        payload = _structured_step_output("notch")
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)
        supervisor_kwargs = {}

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **kwargs: (supervisor_kwargs.update(kwargs), supervisor)[1],
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
                user_query="Extract findings for a newly requested scope",
                chat_route_mode="flow",
                chat_route_target_id=str(flow.id),
                inspection_context=executor.PreferredFlowInspectionContext(
                    flow_id=str(flow.id),
                    flow_run_id="prior-run",
                    document_id="doc-1",
                    result_refs=(
                        "extraction-result:22222222-2222-2222-2222-222222222222",
                    ),
                ),
            )
        ]

        event_types = [event.get("type") for event in events]
        assert "CHAT_OUTPUT_READY" in event_types
        assert "FLOW_FINISHED" in event_types
        assert supervisor_kwargs["inspection_context"] is not None
        assert len(persisted_requests) == 1
        persisted_request = persisted_requests[0]
        assert persisted_request.document_id == "doc-1"
        assert persisted_request.adapter_key == "gene_expression"
        assert persisted_request.agent_key == "gene-expression"
        assert persisted_request.source_kind is _executor_module().CurationExtractionSourceKind.FLOW
        assert persisted_request.origin_session_id == "flow-session-1"
        assert persisted_request.flow_run_id is not None
        assert persisted_request.trace_id == "trace-1"
        assert persisted_request.user_id == "u1"
        assert persisted_request.candidate_count == 1
        assert persisted_request.metadata["tool_name"] == "ask_gene_expression_specialist"
        assert persisted_request.metadata["flow_id"] == str(flow.id)

    @pytest.mark.asyncio
    async def test_persists_flow_run_id_on_flow_extraction_envelopes(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        persisted_requests = []
        payload = _structured_step_output("notch")
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
                user_query="Extract findings",
                flow_run_id="batch-123",
            )
        ]

        assert "FLOW_FINISHED" in [event.get("type") for event in events]
        assert len(persisted_requests) == 1
        assert persisted_requests[0].flow_run_id == "batch-123"

    @pytest.mark.asyncio
    async def test_reuses_trace_context_when_retrying_flow_run(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        captured = {}

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**kwargs):
            captured.update(kwargs)
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-existing"}}
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="s1",
                flow_run_id="flow-run-existing",
                trace_context={"trace_id": "trace-existing"},
            )
        ]

        assert events[0]["type"] == "FLOW_STARTED"
        assert captured["trace_context"] == {"trace_id": "trace-existing"}

    @pytest.mark.asyncio
    async def test_retry_routes_extraction_through_idempotent_database_boundary(
        self,
        monkeypatch,
    ):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        persisted_requests = []
        payload = _structured_step_output("notch")
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _recording_persist_idempotent_extraction_results(persisted_requests),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {"type": "CHAT_OUTPUT_READY", "data": {}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
                flow_run_id="flow-run-existing",
            )
        ]

        assert "FLOW_FINISHED" in [event.get("type") for event in events]
        assert len(persisted_requests) == 1
        assert persisted_requests[0].flow_run_id == "flow-run-existing"
        assert persisted_requests[0].idempotency_key.startswith("flow-extraction:")
        assert persisted_requests[0].payload_hash

    @pytest.mark.asyncio
    async def test_marks_flow_failed_when_extraction_persistence_fails(self, monkeypatch):
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene-expression", step_goal="Extract genes"),
        ])
        runtime_reports = []
        payload = _structured_step_output("notch")
        completed_step = _make_completed_step(
            agent_id="gene-expression",
            agent_name="Gene Expression",
            tool_name="ask_gene_expression_specialist",
            step=1,
            adapter_key="gene_expression",
            payload=payload,
        )

        supervisor = MagicMock(name="Flow Supervisor")
        supervisor._flow_unavailable_steps = []
        supervisor._flow_execution_state = _make_flow_execution_state(completed_step)

        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: supervisor,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.DocumentContext.fetch",
            AsyncMock(return_value=SimpleNamespace(section_count=lambda: 0)),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        def _raise_persistence(_request):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(
            "src.lib.flows.executor.persist_idempotent_extraction_results",
            _raise_persistence,
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.report_runtime_exception",
            lambda exc, **kwargs: runtime_reports.append((exc, kwargs)),
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_gene_expression_specialist"},
            }
            yield {
                "type": "RUN_FINISHED",
                "data": {"response": "Stale success must not escape."},
            }

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        events = [
            event
            async for event in execute_flow(
                flow,
                user_id="u1",
                session_id="flow-session-1",
                document_id="doc-1",
                user_query="Extract findings",
            )
        ]

        event_types = [event.get("type") for event in events]
        assert "RUN_FINISHED" not in event_types
        assert "FLOW_ERROR" in event_types
        flow_finished = next(e for e in events if e.get("type") == "FLOW_FINISHED")
        assert flow_finished["data"]["status"] == "failed"
        assert "db unavailable" in (flow_finished["data"]["failure_reason"] or "")
        assert len(runtime_reports) == 1
        reported_exc, report_kwargs = runtime_reports[0]
        assert isinstance(reported_exc, RuntimeError)
        assert report_kwargs["component"] == "flow_executor"
        assert report_kwargs["operation"] == "extraction_persistence_failed"
        context = report_kwargs["context"]
        assert UUID(context.pop("flow_run_id"))
        assert context == {
            "document_id": "doc-1",
            "session_id": "flow-session-1",
            "trace_id": "trace-1",
            "candidate_count": 1,
            "extraction_output_required": True,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("benchmark", [False, True])
async def test_chat_formatter_delivers_all_custom_rows_through_bound_tools(monkeypatch, benchmark):
    """A long custom extraction is rendered in full by the application, not the model."""
    from agents.tool_context import ToolContext
    from src.lib.flows.chat_output_delivery import (
        chat_output_delivery_scope,
        deliver_projected_chat_output,
    )
    from contextlib import nullcontext
    from src.lib.openai_agents.benchmark_routing import benchmark_route_plan
    from src.lib.flows.output_projection import FlowOutputArtifact, FlowOutputArtifactBundle, FlowOutputField
    from src.lib.openai_agents.tools.output_formatter_tools import build_output_formatter_tools
    executor = _executor_module()
    rows = [
        {"object.object_id": f"observation-{i}", "object.attribute.phenotype": f"Phenotype {i}",
         "object.attribute.genotype": f"genotype-{i}", "object.evidence_record_ids": [f"evidence-{i}"]}
        for i in range(82)
    ]
    bundle = FlowOutputArtifactBundle(
        flow_name="Phenotype flow", artifacts=[FlowOutputArtifact(
            source_key="phenotypes", envelope_id="saved-envelope", object_count=82,
            rows_by_source={"object": rows, "evidence": [{"evidence.evidence_record_id": "evidence-81", "evidence.verified_quote": "Exact source quote"}],
                            "validation_finding": [{"validation.message": "Requires review",
                                "validation.candidate_matches": [{"value": "TEST:1", "label": "Possible match"}],
                                "validation.lookup_attempts": [{"method": "search_alleles_bulk", "candidate_count": 26, "lookup_status": "ambiguous"}],
                                "validation.target": {"object_id": "observation-81", "field_path": "attributes.identity"}}]},
        )], field_catalog=[
            FlowOutputField(ref="object.attribute.phenotype", label="Phenotype", row_source="object", value_type="string"),
            FlowOutputField(ref="object.attribute.genotype", label="Genotype", row_source="object", value_type="string"),
        ],
    )
    monkeypatch.setattr(executor, "_build_terminal_flow_artifact_bundle", lambda **kwargs: bundle)
    captured = {}
    agent = SimpleNamespace()
    def get_agent(agent_id, **kwargs):
        captured.update(agent_id=agent_id, kwargs=kwargs)
        return agent
    monkeypatch.setattr(executor, "get_agent_by_id", get_agent)
    plan = {"format": "chat", "row_source": "object", "columns": [
        {"key": "genotype", "header": "Genotype", "field_ref": "object.attribute.genotype"},
        {"key": "phenotype", "header": "Phenotype", "field_ref": "object.attribute.phenotype"},
    ]}
    async def invoke(ctx, arguments):
        captured["query"] = json.loads(arguments)["query"]
        captured["run_config"] = ctx.run_config
        tools = build_output_formatter_tools(
            bundle=captured["kwargs"]["formatter_bundle"], output_format="chat",
            formatter_agent_id="chat_output_formatter", deliver_chat_output=deliver_projected_chat_output,
        )
        finalize = next(tool for tool in tools if tool.name == "finalize_chat_output")
        finalize_args = json.dumps({"plan_json": json.dumps(plan)})
        captured["finalize"] = json.loads(await finalize.on_invoke_tool(
            ToolContext(context=None, tool_name=finalize.name, tool_call_id="finalize", tool_arguments=finalize_args),
            finalize_args,
        ))
        return "Chat output delivered."
    def streaming(**kwargs):
        assert kwargs["agent"] is agent and kwargs["propagate_errors"]
        assert kwargs["inline_chat_persistence"] is False
        return SimpleNamespace(on_invoke_tool=invoke)
    monkeypatch.setattr(executor, "_create_streaming_tool", streaming)
    instructions = "Show all records in two columns: Genotype, Phenotype."
    tool = executor._make_flow_chat_output_tool(
        agent_id="chat_output_formatter", output_format="chat", tool_name="ask_chat_output_formatter_specialist",
        tool_description="Display results", specialist_name="Chat Output", base_context={"db_user_id": 22, "authenticated_groups": []},
        step_instruction_prefix=instructions, completed_steps=[], flow_name="Phenotype flow", flow_run_id="run", document_id="paper",
        node_data={"custom_instructions": instructions, "step_goal": "Display every phenotype"}, source_node_ids=["extractor"],
    )
    arguments = json.dumps({"query": "Use the requested columns"})
    ctx = ToolContext(context=None, tool_name=tool.name, tool_call_id="chat-call", tool_arguments=arguments)
    routing = benchmark_route_plan({"agent:chat_output_formatter": {
        "provider": "test-provider", "model": "test-model", "reasoning_effort": "low",
    }}) if benchmark else nullcontext()
    with routing, chat_output_delivery_scope() as delivery:
        output = await tool.on_invoke_tool(ctx, arguments)
    receipt = json.loads(output)
    assert receipt["delivered"] is True
    assert receipt["projection_summary"]["row_count"] == 82
    assert "Phenotype 81" not in output
    table_lines = (delivery.output or "").split("\n")
    assert len(table_lines) == 84
    assert table_lines[-1] == "| genotype-81 | Phenotype 81 |"
    assert "Showing" not in (delivery.output or "")
    assert captured["agent_id"] == "chat_output_formatter"
    assert captured["kwargs"]["db_user_id"] == 22
    assert captured["kwargs"]["authenticated_groups"] == []
    assert captured["kwargs"]["formatter_bundle"] is bundle
    if benchmark:
        assert captured["kwargs"]["benchmark_route_slot"] == "agent:chat_output_formatter"
        assert captured["kwargs"]["model_id_override"] == "test-model"
        assert captured["kwargs"]["model_provider_override"] == "test-provider"
        assert captured["kwargs"]["model_reasoning_override"] == "low"
    else:
        assert "benchmark_route_slot" not in captured["kwargs"]
    contexts = captured["kwargs"]["additional_runtime_context"]
    assert contexts[0] == instructions
    assert "Phenotype 81" not in contexts[1]
    assert "search_alleles_bulk" not in contexts[1]
    assert "Exact source quote" not in contexts[1]
    payload = json.loads(contexts[1][contexts[1].index("{"):])
    assert payload["row_sources"] == {"artifact": 0, "object": 82, "evidence": 1, "validation_finding": 1}
    assert payload["curator_output_request"]["custom_instructions"] == instructions
    assert captured["query"] == "Use the requested columns"


def test_flow_chat_step_takes_rendered_output_from_delivery_scope_not_tool_result(monkeypatch):
    """The executor holds rendered chat content; the supervisor sees only a receipt."""
    from src.lib.flows.chat_output_delivery import deliver_projected_chat_output

    executor = _executor_module()
    table = "| Gene |\n| --- |\n| unc-54 |"

    def _chat_tool(*, tool_name, tool_description, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def _tool(query: str) -> str:
            receipt = await deliver_projected_chat_output(table, {"status": "ok", "delivered": True})
            return json.dumps(receipt)

        return _tool

    def _streaming_tool(*, tool_name, tool_description, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def _tool(query: str) -> str:
            return "Document read."

        return _tool

    monkeypatch.setattr(executor, "get_agent_by_id", lambda *_args, **_kwargs: MagicMock(spec=Agent))
    monkeypatch.setattr(executor, "_create_streaming_tool", _streaming_tool)
    monkeypatch.setattr(executor, "_make_flow_chat_output_tool", _chat_tool)
    flow = _make_output_attachment_flow([
        _task_input_node(),
        _agent_node("gene", "gene"),
        _agent_node("chat", "chat_output_formatter"),
    ], source_node_id="gene", output_node_id="chat")
    tools, _, _, execution_state = get_non_extraction_step_tools(
        flow, document_id="doc-1", include_unavailable=True
    , doc_context=DocumentContext(document_id="doc-1", user_id="user"),)
    tool_ctx = tool_context("flow_step_tool", run_config=None)

    asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "read"})))
    result = asyncio.run(tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "show"})))

    completed_step = execution_state["completed_steps"][1]
    assert completed_step["agent_id"] == "chat_output_formatter"
    terminal = executor._finish_after_output_delivery(
        execution_state, [], None, [SimpleNamespace(tool=tools[1], output=result)],
    )
    assert terminal.is_final_output and terminal.final_output == result
    assert completed_step["projected_chat_output"] == table
    assert "unc-54" not in result
    assert "unc-54" not in completed_step["output"]
    assert json.loads(completed_step["output"])["delivered"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected_turns", [
    ("saved", 2), ("direct", 2), ("undelivered", 3), ("failed", 3), ("wrong_node", 3),
    ("partial", 4), ("multiple", 3), ("no_output", 2),
])
async def test_supervisor_model_turns_after_step_completion(monkeypatch, mode, expected_turns):
    from agents import Runner
    from src.lib.openai_agents.streaming_tools import add_specialist_event, set_live_event_list
    from tests.unit.lib.flows.test_formatter_completion_stop_flow import _ScriptedStreamingFormatterModel

    executor = _executor_module()
    nodes = [_task_input_node(), _agent_node("source", "gene")]
    outputs = []
    if mode != "no_output":
        outputs.append("file")
        nodes.append(_agent_node("file", "csv_formatter"))
        if mode == "direct":
            nodes[-1]["data"]["export_execution_mode"] = "direct"
    if mode in {"multiple", "partial"}:
        outputs.append("second")
        nodes.append(_agent_node("second", "json_formatter"))
    flow = (_make_output_attachment_flow(nodes, source_node_id="source", output_node_id=outputs)
            if outputs else _make_flow(nodes))

    save = json.dumps({"status": "ok", "file_id": "saved", "filename": "data.csv",
                       "download_url": "/api/files/saved/download",
                       "formatter_node_id": "different" if mode == "wrong_node" else "file"})

    def file_tool(*, tool_name, tool_description, **kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def export(query: str, output_filename_descriptor: str = "") -> str:
            # Only a direct export's return value comes from the finalizer.
            if mode in {"direct", "undelivered"}:
                return save
            receipt = save
            if kwargs["agent_id"] == "json_formatter":
                receipt = json.dumps({**json.loads(save), "formatter_node_id": "second"})
            if mode == "failed" or (mode == "partial" and kwargs["agent_id"] == "csv_formatter"):
                receipt = json.dumps({"status": "failed", "saved_file": False})
            add_specialist_event({"type": "TOOL_COMPLETE", "details": {"toolName": "finalize_and_save"},
                                  "internal": {"tool_output": receipt}})
            return receipt
        return export

    def source_tool(*, tool_name, tool_description, **kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def analyze(query: str) -> str:
            return "Analysis complete"
        return analyze

    monkeypatch.setattr(executor, "_make_flow_runtime_formatter_tool", file_tool)
    monkeypatch.setattr(executor, "_create_streaming_tool", source_tool)
    monkeypatch.setattr(executor, "get_agent_by_id", lambda *_a, **_kw: MagicMock(spec=Agent))
    monkeypatch.setattr(executor, "_flow_step_candidate_expected_sources", lambda **_kw: [])
    monkeypatch.setattr(executor, "get_agent_config", lambda _: SimpleNamespace(
        model="gpt-6.1-sol", temperature=0.0, reasoning=None))
    model = _ScriptedStreamingFormatterModel([])
    monkeypatch.setattr(executor, "get_model_for_agent", lambda *a, **kw: model)
    supervisor = create_flow_supervisor(flow)
    state = supervisor._flow_execution_state
    model.steps = [(name, {"query": "run"}) for name in state["ordered_tool_names"]]
    events = []
    set_live_event_list(events)
    try:
        run = Runner.run_streamed(supervisor, "Run", run_config=SDKRunConfig(tracing_disabled=True))
        items = [event.item async for event in run.stream_events() if event.type == "run_item_stream_event"]
    finally:
        set_live_event_list(None)
    assert len(model.requests) == expected_turns
    assert sum(item.type == "tool_call_output_item" for item in items) == len(model.steps)
    if mode in {"saved", "direct", "multiple"}:
        assert json.loads(run.final_output)["formatter_node_id"] == outputs[-1]
    else:
        assert run.final_output == "Output ready."


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["saved", "direct"])
@pytest.mark.parametrize("user_query", [None, "Does the spreadsheet need re-embedding?"])
async def test_file_only_flow_tool_short_circuit_vs_supervisor_answer_with_scripted_sdk_model(
    monkeypatch, mode, user_query
):
    """Distinguish tool-receipt short-circuits from authored supervisor prose end to end."""
    from agents import Runner
    from src.lib.flows.outcome import FlowRunOutcome
    from src.lib.openai_agents.streaming_tools import add_specialist_event, set_live_event_list
    from tests.unit.lib.flows.test_formatter_completion_stop_flow import _ScriptedStreamingFormatterModel

    executor = _executor_module()
    nodes = [
        _task_input_node(),
        _agent_node("source", "gene"),
        _agent_node("file", "csv_formatter"),
    ]
    if mode == "direct":
        nodes[-1]["data"]["export_execution_mode"] = "direct"
    flow = _make_output_attachment_flow(nodes, source_node_id="source", output_node_id="file")

    file_details = {
        "status": "ok",
        "file_id": "saved-csv",
        "filename": "reagents.csv",
        "format": "csv",
        "download_url": "/api/files/saved-csv/download",
        "formatter_node_id": "file",
        "source_node_id": "source",
        "source_node_ids": ["source"],
    }
    receipt = json.dumps(file_details)

    def file_tool(*, tool_name, tool_description, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def export(query: str, output_filename_descriptor: str = "") -> str:
            if mode == "saved":
                add_specialist_event(
                    {
                        "type": "TOOL_COMPLETE",
                        "details": {"toolName": "finalize_and_save"},
                        "internal": {"tool_output": receipt},
                    }
                )
            return receipt

        return export

    def source_tool(*, tool_name, tool_description, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def analyze(query: str) -> str:
            return "Analysis complete"

        return analyze

    monkeypatch.setattr(executor, "_make_flow_runtime_formatter_tool", file_tool)
    monkeypatch.setattr(executor, "_create_streaming_tool", source_tool)
    monkeypatch.setattr(executor, "get_agent_by_id", lambda *_a, **_kw: MagicMock(spec=Agent))
    monkeypatch.setattr(executor, "_flow_step_candidate_expected_sources", lambda **_kw: [])
    monkeypatch.setattr(
        executor,
        "get_agent_config",
        lambda _: SimpleNamespace(model="gpt-6.1-sol", temperature=0.0, reasoning=None),
    )
    model = _ScriptedStreamingFormatterModel([])
    monkeypatch.setattr(executor, "get_model_for_agent", lambda *a, **kw: model)

    async def _run_with_real_sdk(**kwargs):
        supervisor_agent = kwargs["agent"]
        state = supervisor_agent._flow_execution_state
        model.steps = [(name, {"query": "run"}) for name in state["ordered_tool_names"]]
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-sdk-file"}}
        live_events = []
        set_live_event_list(live_events)
        try:
            run = Runner.run_streamed(
                supervisor_agent,
                "Run",
                run_config=SDKRunConfig(tracing_disabled=True),
            )
            async for sdk_event in run.stream_events():
                if sdk_event.type != "run_item_stream_event":
                    continue
                if sdk_event.item.type == "tool_call_output_item":
                    completed = state["completed_steps"][-1]
                    if completed["node_id"] == "file":
                        yield {"type": "FILE_READY", "details": file_details}
                    yield {
                        "type": "TOOL_COMPLETE",
                        "details": {"toolName": completed["tool_name"]},
                    }
        finally:
            set_live_event_list(None)
        # Mirrors runner.py:2604 copying run.final_output into RUN_FINISHED.response
        # when the SDK run ended via tools_to_final_output with no streamed prose.
        yield {"type": "RUN_FINISHED", "data": {"response": str(run.final_output)}}

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", _run_with_real_sdk)

    events = [
        event
        async for event in execute_flow(
            flow,
            user_id="u1",
            session_id="s1",
            user_query=user_query,
        )
    ]
    event_types = [event.get("type") for event in events]

    outcome = FlowRunOutcome()
    for event in events:
        flat_event = {"type": str(event.get("type") or ""), **(event.get("data") or {})}
        if "details" in event:
            flat_event["details"] = event["details"]
        outcome.observe(flat_event)

    assert "FILE_READY" in event_types
    assert outcome.status == "completed"
    if user_query is None:
        # No curator chat question: SDK stops at tool delivery and raw JSON receipt is never surfaced.
        assert len(model.requests) == 2
        assert "RUN_FINISHED" not in event_types
        assert outcome.final_user_visible_text is None
    else:
        # Curator chat question present on file-only flow: supervisor runs closing turn and prose is preserved.
        assert len(model.requests) == 3
        assert "RUN_FINISHED" in event_types
        assert outcome.final_user_visible_text == "Output ready."
        assert "file_id" not in outcome.final_user_visible_text


@pytest.mark.asyncio
async def test_mixed_independent_terminal_specialist_with_user_query_skips_extra_supervisor_turn(
    monkeypatch,
):
    """Mixed file + independent terminal specialist text stops on tool delivery even with user_query."""
    from agents import Runner
    from src.lib.flows.outcome import FlowRunOutcome
    from src.lib.openai_agents.streaming_tools import add_specialist_event, set_live_event_list
    from tests.unit.lib.flows.test_formatter_completion_stop_flow import _ScriptedStreamingFormatterModel

    executor = _executor_module()
    flow = _make_output_attachment_flow(
        [
            _task_input_node(),
            _agent_node("source", "gene"),
            _agent_node("priority", "disease"),
            _agent_node("file", "csv_formatter"),
        ],
        source_node_id="source",
        output_node_id="file",
    )
    file_details = {
        "status": "ok",
        "file_id": "saved-mixed-csv",
        "filename": "mixed.csv",
        "format": "csv",
        "download_url": "/api/files/saved-mixed-csv/download",
        "formatter_node_id": "file",
        "source_node_id": "source",
        "source_node_ids": ["source"],
    }
    receipt = json.dumps(file_details)

    def file_tool(*, tool_name, tool_description, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def export(query: str, output_filename_descriptor: str = "") -> str:
            add_specialist_event(
                {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": "finalize_and_save"},
                    "internal": {"tool_output": receipt},
                }
            )
            return receipt

        return export

    def source_tool(*, tool_name, tool_description, **kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def analyze(query: str) -> str:
            if "disease" in tool_name:
                return "Priority: High — relevant terms found."
            return "Extracted rows."

        return analyze

    monkeypatch.setattr(executor, "_make_flow_runtime_formatter_tool", file_tool)
    monkeypatch.setattr(executor, "_create_streaming_tool", source_tool)
    monkeypatch.setattr(executor, "get_agent_by_id", lambda *_a, **_kw: MagicMock(spec=Agent))
    monkeypatch.setattr(executor, "_flow_step_candidate_expected_sources", lambda **_kw: [])
    monkeypatch.setattr(
        executor,
        "get_agent_config",
        lambda _: SimpleNamespace(model="gpt-6.1-sol", temperature=0.0, reasoning=None),
    )
    model = _ScriptedStreamingFormatterModel([])
    monkeypatch.setattr(executor, "get_model_for_agent", lambda *a, **kw: model)

    async def _run_with_real_sdk(**kwargs):
        supervisor_agent = kwargs["agent"]
        state = supervisor_agent._flow_execution_state
        model.steps = [(name, {"query": "run"}) for name in state["ordered_tool_names"]]
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-sdk-mixed"}}
        live_events = []
        set_live_event_list(live_events)
        try:
            run = Runner.run_streamed(
                supervisor_agent,
                "Run",
                run_config=SDKRunConfig(tracing_disabled=True),
            )
            async for sdk_event in run.stream_events():
                if sdk_event.type != "run_item_stream_event":
                    continue
                if sdk_event.item.type == "tool_call_output_item":
                    completed = state["completed_steps"][-1]
                    if completed["node_id"] == "file":
                        yield {"type": "FILE_READY", "details": file_details}
                    yield {
                        "type": "TOOL_COMPLETE",
                        "details": {"toolName": completed["tool_name"]},
                    }
        finally:
            set_live_event_list(None)
        yield {"type": "RUN_FINISHED", "data": {"response": str(run.final_output)}}

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", _run_with_real_sdk)

    events = [
        event
        async for event in execute_flow(
            flow,
            user_id="u1",
            session_id="s1",
            user_query="Does the spreadsheet need re-embedding?",
        )
    ]
    event_types = [event.get("type") for event in events]
    assert len(model.requests) == 3  # 1 per step; no extra closing model call
    assert "CHAT_OUTPUT_READY" in event_types
    assert "FILE_READY" in event_types
    assert "RUN_FINISHED" not in event_types
    outcome = FlowRunOutcome()
    for event in events:
        flat_event = {"type": str(event.get("type") or ""), **(event.get("data") or {})}
        if "details" in event:
            flat_event["details"] = event["details"]
        outcome.observe(flat_event)
    assert outcome.final_user_visible_text == "Priority: High — relevant terms found."


@pytest.mark.asyncio
async def test_mixed_finalized_empty_and_file_formatter_skips_extra_supervisor_turn(
    monkeypatch,
):
    """A finalized-empty step alongside a file formatter already supplies canonical chat text."""
    from agents import Runner
    from src.lib.flows.outcome import FlowRunOutcome
    from src.lib.openai_agents.streaming_tools import add_specialist_event, set_live_event_list
    from tests.unit.lib.flows.test_formatter_completion_stop_flow import _ScriptedStreamingFormatterModel

    executor = _executor_module()
    flow = _make_output_attachment_flow(
        [
            _task_input_node(),
            _agent_node("source", "gene"),
            _agent_node("empty_step", "disease"),
            _agent_node("file", "csv_formatter"),
        ],
        source_node_id="source",
        output_node_id="file",
    )
    file_details = {
        "status": "ok",
        "file_id": "saved-mixed-empty-csv",
        "filename": "mixed_empty.csv",
        "format": "csv",
        "download_url": "/api/files/saved-mixed-empty-csv/download",
        "formatter_node_id": "file",
        "source_node_id": "source",
        "source_node_ids": ["source"],
    }
    receipt = json.dumps(file_details)

    def file_tool(*, tool_name, tool_description, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def export(query: str, output_filename_descriptor: str = "") -> str:
            add_specialist_event(
                {
                    "type": "TOOL_COMPLETE",
                    "details": {"toolName": "finalize_and_save"},
                    "internal": {"tool_output": receipt},
                }
            )
            return receipt

        return export

    def source_tool(*, tool_name, tool_description, **kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def analyze(query: str) -> str:
            if "disease" in tool_name:
                return ""
            return "Extracted rows."

        return analyze

    monkeypatch.setattr(executor, "_make_flow_runtime_formatter_tool", file_tool)
    monkeypatch.setattr(executor, "_create_streaming_tool", source_tool)
    monkeypatch.setattr(executor, "get_agent_by_id", lambda *_a, **_kw: MagicMock(spec=Agent))
    monkeypatch.setattr(executor, "_flow_step_candidate_expected_sources", lambda **_kw: [])
    monkeypatch.setattr(
        executor,
        "get_agent_config",
        lambda _: SimpleNamespace(model="gpt-6.1-sol", temperature=0.0, reasoning=None),
    )
    model = _ScriptedStreamingFormatterModel([])
    monkeypatch.setattr(executor, "get_model_for_agent", lambda *a, **kw: model)

    async def _run_with_real_sdk(**kwargs):
        supervisor_agent = kwargs["agent"]
        state = supervisor_agent._flow_execution_state
        model.steps = [(name, {"query": "run"}) for name in state["ordered_tool_names"]]
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-sdk-mixed-empty"}}
        live_events = []
        set_live_event_list(live_events)
        try:
            run = Runner.run_streamed(
                supervisor_agent,
                "Run",
                run_config=SDKRunConfig(tracing_disabled=True),
            )
            async for sdk_event in run.stream_events():
                if sdk_event.type != "run_item_stream_event":
                    continue
                if sdk_event.item.type == "tool_call_output_item":
                    completed = state["completed_steps"][-1]
                    if completed["node_id"] == "empty_step":
                        completed["extraction_handoff_audit"] = {
                            "candidateExpected": False,
                            "finalizedEmptyExtraction": True,
                        }
                    if completed["node_id"] == "file":
                        yield {"type": "FILE_READY", "details": file_details}
                    yield {
                        "type": "TOOL_COMPLETE",
                        "details": {"toolName": completed["tool_name"]},
                    }
        finally:
            set_live_event_list(None)
        yield {"type": "RUN_FINISHED", "data": {"response": str(run.final_output)}}

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", _run_with_real_sdk)

    events = [
        event
        async for event in execute_flow(
            flow,
            user_id="u1",
            session_id="s1",
            user_query="Does the spreadsheet need re-embedding?",
        )
    ]
    event_types = [event.get("type") for event in events]
    assert len(model.requests) == 3  # 1 per step; no extra closing call
    assert "CHAT_OUTPUT_READY" in event_types
    assert "FILE_READY" in event_types
    assert "RUN_FINISHED" not in event_types
    outcome = FlowRunOutcome()
    for event in events:
        flat_event = {"type": str(event.get("type") or ""), **(event.get("data") or {})}
        if "details" in event:
            flat_event["details"] = event["details"]
        outcome.observe(flat_event)
    assert outcome.status == "completed"
    assert "finalized with no results" in (outcome.final_user_visible_text or "")


class TestFlowStepProgressEvents:
    """Contract for the step progress curators see while a flow runs.

    Counting rule: a flow's steps are its executable nodes in run order. Task
    input and attached validators are not steps of their own, steps cannot be
    skipped (an unavailable step fails the flow before it starts), and a step
    that is retried reports the same position again.
    """

    @staticmethod
    def _collect_step_started(tools, calls):
        from src.lib.openai_agents.streaming_tools import (
            clear_collected_events,
            get_collected_events,
        )

        tool_ctx = tool_context("flow_step_tool", run_config=None)
        clear_collected_events()
        results = []
        try:
            for index in calls:
                try:
                    results.append(
                        asyncio.run(
                            tools[index].on_invoke_tool(
                                tool_ctx, json.dumps({"query": "run"})
                            )
                        )
                    )
                except RuntimeError as exc:
                    results.append(exc)
            events = [
                event
                for event in get_collected_events()
                if event.get("type") == "FLOW_STEP_STARTED"
            ]
        finally:
            clear_collected_events()
        return results, events

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_each_started_step_reports_position_total_and_display_name(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return f"ok:{tool_name}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        flow = _make_flow([
            _task_input_node(),
            _agent_node("n1", "gene", display_name="Find genes in the paper"),
            _agent_node("n2", "disease", display_name="Find disease findings"),
        ])
        tools, _ = get_non_extraction_step_tools(flow, flow_run_id="flow-run-progress")

        _results, events = self._collect_step_started(tools, [0, 1])

        assert [event["data"] for event in events] == [
            {
                "flow_id": str(flow.id),
                "flow_name": "Test Flow",
                "flow_run_id": "flow-run-progress",
                "step": 1,
                "total_steps": 2,
                "step_name": "Find genes in the paper",
            },
            {
                "flow_id": str(flow.id),
                "flow_name": "Test Flow",
                "flow_run_id": "flow-run-progress",
                "step": 2,
                "total_steps": 2,
                "step_name": "Find disease findings",
            },
        ]
        assert all(event["timestamp"] for event in events)

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_rejected_out_of_order_call_does_not_report_a_started_step(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(name_override=tool_name, description_override=tool_description)
            async def _tool(query: str) -> str:
                return f"ok:{tool_name}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        tools, _ = get_all_agent_tools(_make_flow([
            _agent_node("n1", "gene"),
            _agent_node("n2", "disease"),
        ]))

        results, events = self._collect_step_started(tools, [1])

        assert "Flow step order is strict" in results[0]
        assert events == []

    @patch("src.lib.flows.executor._create_streaming_tool")
    @patch("src.lib.flows.executor.get_agent_by_id")
    def test_retried_step_reports_the_same_position_again(
        self, mock_get_agent, mock_streaming
    ):
        mock_get_agent.return_value = MagicMock(spec=Agent, instructions="Base")
        attempts = []

        def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
            @function_tool(
                name_override=tool_name,
                description_override=tool_description,
                failure_error_function=None,
            )
            async def _tool(query: str) -> str:
                attempts.append(tool_name)
                if len(attempts) == 1:
                    raise RuntimeError("first attempt failed")
                return f"ok:{tool_name}"

            return _tool

        mock_streaming.side_effect = _make_streaming_tool
        tools, _ = get_non_extraction_step_tools(_make_flow([
            _agent_node("n1", "gene", display_name="Find genes"),
            _agent_node("n2", "disease", display_name="Find diseases"),
        ]))

        results, events = self._collect_step_started(tools, [0, 0, 1])

        assert isinstance(results[0], RuntimeError)
        assert [(event["data"]["step"], event["data"]["step_name"]) for event in events] == [
            (1, "Find genes"),
            (1, "Find genes"),
            (2, "Find diseases"),
        ]
        assert {event["data"]["total_steps"] for event in events} == {2}

    @pytest.mark.asyncio
    async def test_flow_started_counts_only_steps_that_run(self, monkeypatch):
        flow = MagicMock()
        flow.name = "Sidecar Flow"
        flow.id = "22222222-2222-2222-2222-222222222222"
        flow.flow_definition = {
            "version": "1.1",
            "nodes": [
                _task_input_node(),
                _agent_node("extract_1", "gene_extractor"),
                _agent_node("validator_1", "custom_validator"),
                _agent_node("prep_1", "curation_prep"),
            ],
            "edges": [
                {"id": "e1", "source": "node_task", "target": "extract_1"},
                {
                    "id": "e2",
                    "source": "extract_1",
                    "target": "validator_1",
                    "role": "validation_attachment",
                    "satisfies_binding_id": "alliance.gene.identity",
                },
                {"id": "e3", "source": "extract_1", "target": "prep_1"},
            ],
            "entry_node_id": "node_task",
        }
        monkeypatch.setattr(
            "src.lib.flows.executor.create_flow_supervisor",
            lambda **_kwargs: MagicMock(name="Flow Supervisor"),
        )
        monkeypatch.setattr(
            "src.lib.flows.executor.build_flow_prompt",
            lambda *_args, **_kwargs: "run flow",
        )

        async def _fake_run_agent_streamed(**_kwargs):
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}

        monkeypatch.setattr(
            "src.lib.openai_agents.runner.run_agent_streamed",
            _fake_run_agent_streamed,
        )

        stream = execute_flow(flow, user_id="u1", session_id="s1")
        flow_started = await anext(stream)
        await stream.aclose()

        assert flow_started["type"] == "FLOW_STARTED"
        assert flow_started["data"]["total_steps"] == 2


@pytest.mark.parametrize("user_id", [None, "user"])
def test_document_builder_requires_prepared_context_before_construction(monkeypatch, user_id):
    executor = _executor_module()
    fetch = AsyncMock()
    monkeypatch.setattr(executor.DocumentContext, "fetch", fetch)
    with pytest.raises(ValueError, match="requires prepared doc_context"):
        executor.get_all_agent_tools(SimpleNamespace(), document_id="doc", user_id=user_id)
    fetch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistence_fails", [False, True])
@pytest.mark.parametrize("session_id,run_id", [("chat-inspection", "interactive-run"), ("batch-b1-doc-22222222", "b1")])
async def test_fresh_flow_extract_inspect_then_next_step(monkeypatch, caplog, session_id, run_id, persistence_fails):
    """Exercise the real ordered wrapper, manifest and shared inspector together."""
    from tests.unit.lib.openai_agents.test_inspect_results import _payload, _metadata, DOCUMENT_ID
    from src.lib.openai_agents import inspect_results as inspector
    from src.lib.openai_agents import result_inspection_views as views
    executor = _executor_module()
    payload = _payload()
    payload["specialist_explanation"] = "Exact original explanation"
    objects = []
    for index in range(105):
        obj = deepcopy(payload["extracted_objects"][0])
        obj["pending_ref_id"] = f"assertion-{index}"
        obj["payload"]["label"] = f"Object {index}"
        objects.append(obj)
    payload["extracted_objects"] = objects
    payload["validation_findings"] = []
    payload["extracted_objects"][0]["payload"]["symbol"] = "X" * 16000
    stub_completed_review(monkeypatch, payload)
    calls = []
    records = []
    def streaming(agent, tool_name, tool_description, specialist_name, **kwargs):
        @function_tool(name_override=tool_name)
        async def step(query: str) -> str:
            calls.append(tool_name)
            if len(calls) == 1:
                return json.dumps(payload)
            assert len(agent.runtime_kwargs["formatter_bundle"].artifacts) == 1
            return json.dumps({"status": "ok", "file_id": "fixture-file", "filename": "results.csv", "format": "csv"})
        return step
    def build_agent(*args, **kwargs):
        agent = MagicMock(spec=Agent, instructions="Base")
        agent.runtime_kwargs = kwargs
        return agent
    monkeypatch.setattr(executor, "get_agent_by_id", build_agent)
    monkeypatch.setattr(executor, "_create_streaming_tool", streaming)
    monkeypatch.setattr(executor, "get_agent_config", lambda *a: SimpleNamespace(model="gpt-6.1-sol", temperature=0.0, reasoning=None))
    monkeypatch.setattr(executor, "get_model_for_agent", lambda *a, **kw: "gpt-6.1-sol")
    monkeypatch.setattr(executor, "build_model_settings", lambda **kw: ModelSettings())
    persist = _recording_persist_idempotent_extraction_results()
    failure = RuntimeError("fake-secret-database-error")
    reports = []
    monkeypatch.setattr(executor, "report_runtime_exception", lambda exc, **kwargs: reports.append((exc, kwargs)))
    def save(requests):
        if persistence_fails:
            raise failure
        responses = persist(requests)
        records.extend(r.extraction_result for r in responses)
        return responses
    monkeypatch.setattr(executor, "persist_idempotent_extraction_results", save)
    monkeypatch.setattr(executor, "_materialize_flow_domain_envelope_records", lambda *a, **kw: None)
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id", lambda key: _metadata())
    monkeypatch.setattr(inspector, "get_current_session_id", lambda: session_id)
    monkeypatch.setattr(inspector, "get_current_user_id", lambda: "curator-1")
    monkeypatch.setattr(inspector, "list_extraction_results", lambda **kw: records)
    monkeypatch.setattr(views, "readable_document_ids", lambda *a, **kw: {DOCUMENT_ID})
    flow = _make_output_attachment_flow([_agent_node("first", "gene"), _agent_node("second", "csv_formatter")], source_node_id="first", output_node_id="second")
    supervisor = create_flow_supervisor(flow, document_id=DOCUMENT_ID, user_id="curator-1", session_id=session_id, flow_run_id=run_id, doc_context=DocumentContext(document_id=DOCUMENT_ID, user_id="curator-1"))
    tools = {t.name: t for t in supervisor.tools}
    inspect = tools["inspect_results"]
    ctx = tool_context("test", run_config=None)
    initial = json.loads(await inspect.on_invoke_tool(ctx, json.dumps({"action": "list", "target": "this_chat"})))
    assert initial["results"] == []
    if persistence_fails:
        with pytest.raises(RuntimeError) as caught:
            await tools["ask_gene_specialist"].on_invoke_tool(ctx, json.dumps({"query": "extract"}))
        assert str(caught.value) == "Completed flow extraction persistence failed"
        assert str(failure) not in caplog.text
        warning, = [r for r in caplog.records if r.getMessage() == "Completed flow extraction persistence failed"]
        assert warning.exc_info is None
        assert warning.error_type == "RuntimeError"
        assert warning.sentry_skip_event is True
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert len(reports) == 1
        assert "fake-secret" not in json.dumps(reports[0][1])
        assert supervisor._flow_execution_state["completed_steps"] == []
        assert supervisor._flow_execution_state["next_tool_index"] == 0
        listing = json.loads(await inspect.on_invoke_tool(ctx, json.dumps({"action": "list"})))
        assert listing["results"] == []
        return
    manifest = await tools["ask_gene_specialist"].on_invoke_tool(ctx, json.dumps({"query": "extract"}))
    ref = supervisor._flow_execution_state["completed_steps"][0]["inspection_result_ref"]
    assert ref in manifest
    assert len(records) == 1
    read = {"action": "objects", "result_ref": ref, "limit": 40}
    seen = []
    while read:
        page = json.loads(await inspect.on_invoke_tool(ctx, json.dumps(read)))
        assert page["status"] == "ok", page
        seen.extend(page["objects"])
        read = page.get("next_call")
    assert len(seen) == 105
    exact = json.loads(await inspect.on_invoke_tool(ctx, json.dumps({
        "action": "field", "result_ref": ref,
        "object_ref": seen[0]["object_ref"], "field_path": "symbol",
    })))
    assert exact["value"] == "X" * 16000
    assert supervisor._flow_execution_state["next_tool_index"] == 1
    assert supervisor._flow_execution_state["inspected_result_refs"] == set()
    await tools["ask_csv_formatter_specialist"].on_invoke_tool(ctx, json.dumps({"query": "format"}))
    assert len(calls) == 2
    assert len(supervisor._flow_execution_state["completed_steps"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("result_kind", "failure_message"), [
    ("legacy", None),
    ("original", "Flow result inspection manifest is unavailable"),
    ("selected", "Flow selected result inspection manifest is unavailable"),
])
async def test_inspection_manifest_eligibility_is_checked_before_persistence(monkeypatch, caplog, result_kind, failure_message):
    from tests.unit.lib.openai_agents.test_inspect_results import _InspectRecord, _metadata, _payload, DOCUMENT_ID
    executor = _executor_module()
    invalid_payload = {**_payload(), "domain_pack_id": "fake-secret-manifest-content"}
    payload = _payload()
    if result_kind == "original":
        payload = invalid_payload
    elif result_kind == "legacy":
        payload = _structured_step_output("legacy result")
    stub_completed_review(monkeypatch, payload)
    @function_tool(name_override="ask_gene_specialist")
    async def specialist(query: str) -> str:
        return json.dumps(payload)
    monkeypatch.setattr(executor, "get_agent_by_id", lambda *a, **kw: MagicMock(spec=Agent, instructions="Base"))
    monkeypatch.setattr(executor, "_create_streaming_tool", lambda **kw: specialist)
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
                        lambda key: _metadata() if key == "fixture.inspect" else None)
    monkeypatch.setattr("src.lib.openai_agents.result_inspection_views.accepted_view",
                        lambda record, **kw: {"payload_json": invalid_payload})
    persist = MagicMock(return_value=[_InspectRecord()])
    monkeypatch.setattr(executor, "_persist_flow_extraction_candidates", persist)
    reports = []
    monkeypatch.setattr(executor, "report_runtime_exception", lambda exc, **kw: reports.append(exc))
    tools, _, _, state = get_stub_review_step_tools(
        _make_flow([_agent_node("first", "gene")]), include_unavailable=True, enable_result_inspection=True,
        user_id="owner", session_id="chat", document_id=DOCUMENT_ID,
        doc_context=DocumentContext(document_id=DOCUMENT_ID, user_id="owner"),
    )
    ctx = tool_context("test", run_config=None)
    if failure_message is not None:
        with pytest.raises(RuntimeError) as caught:
            await tools[0].on_invoke_tool(ctx, json.dumps({"query": "extract"}))
        assert str(caught.value) == failure_message
        assert "fake-secret-manifest-content" not in caplog.text
        warning, = [r for r in caplog.records if r.getMessage() == failure_message]
        assert warning.exc_info is None
        assert warning.error_type == "ExtractionManifestError"
        assert warning.sentry_skip_event is True
        assert state["completed_steps"] == []
        assert reports == [caught.value]
        assert reports[0].__context__ is None
    else:
        result = await tools[0].on_invoke_tool(ctx, json.dumps({"query": "extract"}))
        assert result == json.dumps(payload)
        assert len(state["completed_steps"]) == 1
        assert "inspection_result_ref" not in state["completed_steps"][0]
    if result_kind == "selected":
        persist.assert_called_once()
    else:
        persist.assert_not_called()


@pytest.mark.parametrize("groups", [[], ["TEAM_A"]])
def test_flow_metadata_context_reaches_document_and_instruction_lookup(monkeypatch, groups):
    executor = _executor_module()
    calls = []
    def metadata(agent_id, **kwargs):
        calls.append(kwargs)
        assert kwargs == {"db_user_id": 17, "authenticated_groups": groups}
        return {"display_name": "Authorized label", "requires_document": True,
                "category": "Extraction", "required_params": []}
    monkeypatch.setattr(executor, "get_agent_metadata", metadata)
    node = _agent_node("extract", "fixture_extractor")
    node["data"].pop("agent_display_name", None)
    flow = _make_flow([node])
    assert executor.flow_requires_document(flow, db_user_id=17, active_groups=groups)
    instructions = executor.build_supervisor_instructions(
        flow, available_tools={"ask_fixture_extractor_specialist"},
        db_user_id=17, active_groups=groups,
    )
    assert "Authorized label" in instructions
    assert len(calls) == 2


@pytest.mark.parametrize("unavailable", ["source", "output"])
def test_output_role_lookup_reports_unavailable_before_category(monkeypatch, unavailable):
    executor = _executor_module()
    flow = _make_output_attachment_flow(
        [_agent_node("source", "fixture_extractor"), _agent_node("output", "chat_output")],
        source_node_id="source", output_node_id="output",
    )
    def metadata(agent_id, **kwargs):
        assert kwargs == {"db_user_id": 17, "authenticated_groups": ["TEAM_A"]}
        if agent_id == ("fixture_extractor" if unavailable == "source" else "chat_output"):
            raise ValueError("not visible")
        return {"display_name": agent_id, "category": "Extraction" if agent_id == "fixture_extractor" else "Output",
                "subcategory": "Formatter" if agent_id == "chat_output" else "", "is_active": True}
    monkeypatch.setattr(executor, "get_agent_metadata", metadata)
    with pytest.raises(executor.FlowTerminalOutputProjectionError) as error:
        executor._runtime_output_sources_by_node_id(flow, db_user_id=17, active_groups=["TEAM_A"])
    assert f"{unavailable} node" in str(error.value)
    assert "unavailable to this user" in str(error.value)
    assert "not an extraction" not in str(error.value)
    assert "not an output formatter" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,reason,status,saved', [
    ('review', 'budget_exhausted', 'review_exhausted', False),
    ('review', 'unsupported_provider', 'review_pending', False),
    ('context', 'unsupported_exact_context_admission', 'review_pending', True),
    ('timeout', 'expired', 'review_exhausted', True),
    ('turns', 'reviewer_turns_exhausted', 'review_exhausted', True),
    ('timeout', None, None, False),
    ('turns', None, None, False),
])
async def test_expected_review_stop_emits_typed_terminal_without_error_report(monkeypatch, kind, reason, status, saved):
    from src.lib.validation_review.admission import ReviewStopped
    flow = _make_flow([_task_input_node(), _agent_node('extract', 'gene')])
    supervisor = MagicMock(name='Configured supervisor')
    supervisor._flow_unavailable_steps = []
    state = _make_flow_execution_state(ordered_tool_names=['ask_gene_specialist'])
    record = SimpleNamespace(
        extraction_result_id='saved-record', adapter_key='fixture', agent_key='extract',
        candidate_count=1, trace_id=None,
    ) if saved else None
    state['pending_review'] = SimpleNamespace(
        record=record, step_id='saved-step', reference=lambda record: {'episode_id': 'saved-episode'},
    )
    supervisor._flow_execution_state = state
    monkeypatch.setattr('src.lib.flows.executor.create_flow_supervisor', lambda **kw: supervisor)
    monkeypatch.setattr('src.lib.flows.executor.build_flow_prompt', lambda *a, **kw: 'Run saved flow')
    reports = []
    monkeypatch.setattr('src.lib.flows.executor.report_runtime_exception', lambda *a, **kw: reports.append(kw))
    async def run(**kwargs):
        yield {'type': 'RUN_STARTED', 'data': {'trace_id': 'review-stop'}}
        from agents import MaxTurnsExceeded
        from src.lib.openai_agents.model_context_view import ContextRecoveryError
        raise {'review': ReviewStopped(reason), 'context': ContextRecoveryError('exact context'),
               'timeout': TimeoutError('timed out'), 'turns': MaxTurnsExceeded('extractor turns')}[kind]
    monkeypatch.setattr('src.lib.openai_agents.runner.run_agent_streamed', run)
    if not saved and kind != 'review':
        from agents import MaxTurnsExceeded
        with pytest.raises(TimeoutError if kind == 'timeout' else MaxTurnsExceeded):
            _ = [event async for event in execute_flow(flow, user_id='owner', session_id='session')]
        return
    events = [event async for event in execute_flow(flow, user_id='owner', session_id='session')]
    finished, = [event for event in events if event['type'] == 'FLOW_FINISHED']
    assert finished['data']['status'] == status
    assert finished['data']['review_reason'] == reason
    assert not reports
    assert not {'FLOW_ERROR', 'RUN_ERROR', 'SPECIALIST_ERROR', 'RUN_FINISHED'} & {event['type'] for event in events}


def _generic_go_candidate_envelope(candidates: list[dict[str, object]]) -> dict[str, object]:
    """Build a canonical generic DomainEnvelope holding exploratory GO candidates.

    Uses the generic pack's native ``generic_extracted_object`` role plus a
    ``metadata_only`` evidence/reference object to verify non-candidate records
    are filtered out of saved-artifact handoffs.
    """
    return {
        "envelope_id": "env-go-candidates-1",
        "domain_pack_id": "generic",
        "status": "extracted",
        "specialist_explanation": "Staged exploratory GO candidates for separate term lookup.",
        "extracted_objects": [
            *[
                {
                    "object_id": f"generic-object-{index}",
                    "object_type": "generic_object",
                    "object_role": "generic_extracted_object",
                    "status": "extracted",
                    "validation_guidance": candidate["validation_guidance"],
                    "payload": {
                        "label": candidate["label"],
                        "source_label": candidate["source_label"],
                        "semantic_class": "go_annotation_candidate",
                        "attributes": {
                            "gene_as_reported": candidate["source_label"],
                            "go_aspect": "biological process",
                            "suggested_term_label": candidate["suggested_term_label"],
                            "proposed_claim": candidate["proposed_claim"],
                        },
                    },
                }
                for index, candidate in enumerate(candidates, start=1)
            ],
            {
                "object_id": "evidence-quote-meta-1",
                "object_type": "evidence_quote",
                "object_role": "metadata_only",
                "status": "extracted",
                "payload": {"quote": "Metadata-only supporting quote must not leak as a candidate."},
            },
        ],
    }


def _gene_envelope(symbol: str) -> dict[str, object]:
    """Build a minimal canonical DomainEnvelope for an unrelated earlier gene step."""
    return {
        "envelope_id": "env-gene-1",
        "domain_pack_id": "gene",
        "status": "extracted",
        "extracted_objects": [
            {
                "object_id": "gene-object-1",
                "object_type": "gene_mention_evidence",
                "object_role": "curatable_unit",
                "status": "extracted",
                "payload": {"gene_symbol": symbol},
            }
        ],
    }


def test_go_lookup_step_receives_preceding_saved_candidates_and_resolves_compact_runtime(
    monkeypatch,
):
    """ALL-1994: GO lookup receives all 4 saved candidates via runtime handoff and compact runtime."""
    from src.lib.config.schema_discovery import resolve_output_schema
    from src.lib.domain_packs.compact_runtime import runtime_for_schema

    executor = _executor_module()
    four_candidates = [
        {
            "source_label": "alpha1",
            "label": "alpha1 — locomotor response to ethanol (BP)",
            "suggested_term_label": "locomotor response to ethanol",
            "proposed_claim": "alpha1 alters ethanol-evoked locomotor recovery.",
            "validation_guidance": "Verify an ethanol-response BP term separately from annotation approval.",
        },
        {
            "source_label": "beta2",
            "label": "beta2 — gravitaxis behavior (BP)",
            "suggested_term_label": "gravitaxis behavior",
            "proposed_claim": "beta2 knockout reduces negative gravitaxis climbing.",
            "validation_guidance": "Check gravitaxis and geotaxis terms; preserve ambiguity if assay is mixed.",
        },
        {
            "source_label": "gamma3",
            "label": "gamma3 — pigment granule assembly (BP)",
            "suggested_term_label": "pigment granule assembly",
            "proposed_claim": "gamma3 restores eye pigmentation in mutant background.",
            "validation_guidance": "Check eye pigmentation / pigment granule terms.",
        },
        {
            "source_label": "delta4",
            "label": "delta4 — unmapped synthetic process label (BP)",
            "suggested_term_label": "unmapped synthetic process label",
            "proposed_claim": "delta4 affects an unmapped experimental phenotype.",
            "validation_guidance": "Report unresolved if QuickGO has no matching term.",
        },
    ]
    gene_payload = _gene_envelope("UNRELATED_GENE")
    go_candidates_payload = _generic_go_candidate_envelope(four_candidates)

    invocations: list[tuple[str, str]] = []
    registry_entries = {
        "gene_extractor": {
            "name": "Gene Extraction Agent",
            "description": "Extract genes",
            "category": "Extraction",
            "subcategory": "Entity Extraction",
            "requires_document": True,
            "required_params": [],
            "output_schema_key": None,
            "is_active": True,
            "visible": True,
            "produces_flow_artifacts": True,
            "curation": {"adapter_key": "gene"},
            "supervisor": {"enabled": True},
        },
        "pdf_extraction": {
            "name": "General PDF Extraction Agent",
            "description": "Extract structured candidates from paper",
            "category": "Extraction",
            "subcategory": "Document Extraction",
            "requires_document": True,
            "required_params": [],
            "output_schema_key": None,
            "is_active": True,
            "visible": True,
            "produces_flow_artifacts": True,
            "curation": {"adapter_key": "generic"},
            "supervisor": {"enabled": True},
        },
        "gene_ontology": {
            "name": "GO Term Lookup Agent",
            "description": "Look up GO terms",
            "category": "Validation",
            "subcategory": "Data Validation",
            "requires_document": False,
            "required_params": [],
            "output_schema_key": "GOTermResultEnvelope",
            "is_active": True,
            "visible": True,
            "produces_flow_artifacts": True,
            "curation": None,
            "supervisor": {"enabled": True, "batchable": True},
        },
    }
    monkeypatch.setattr(
        executor,
        "_resolve_flow_agent_entry",
        lambda agent_id, **_kw: registry_entries.get(agent_id),
    )
    monkeypatch.setattr(
        executor,
        "get_agent_by_id",
        lambda agent_id, **_kw: MagicMock(spec=Agent, instructions=f"Base:{agent_id}"),
    )
    monkeypatch.setattr(
        executor,
        "capture_source_document",
        lambda *_a, **_kw: None,
    )

    def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def _tool(query: str) -> str:
            invocations.append((tool_name, query))
            if tool_name == "ask_gene_extractor_specialist":
                return json.dumps(gene_payload)
            if tool_name == "ask_pdf_extraction_specialist":
                return json.dumps(go_candidates_payload)
            return json.dumps({"status": "ok"})

        return _tool

    monkeypatch.setattr(executor, "_create_streaming_tool", _make_streaming_tool)

    flow = _make_flow(
        [
            _task_input_node("Identify GO candidates and look up their GO terms separately."),
            _agent_node("n_gene", "gene_extractor", display_name="Gene Extraction Agent"),
            _agent_node(
                "n_pdf",
                "pdf_extraction",
                display_name="General PDF Extraction Agent",
                step_goal="Identify paper-supported candidate GO annotations.",
            ),
            _agent_node(
                "n_go",
                "gene_ontology",
                display_name="GO Term Lookup Agent",
                step_goal="Look up GO terms and definitions relevant to the paper-supported GO candidates.",
            ),
        ]
    )

    from src.lib.validation_review.flow import FlowReview

    monkeypatch.setattr(
        "src.lib.validation_review.flow_steps.claim",
        lambda *a, **kw: {"claimed": True, "step_id": f"fixture-step-{kw.get('node_id', 'x')}"},
    )
    monkeypatch.setattr("src.lib.validation_review.flow_steps.stop", lambda *a, **kw: None)

    async def _completed_review(self):
        payload_for_node = gene_payload if self.node_id == "n_gene" else go_candidates_payload
        self.record = SimpleNamespace(
            metadata={
                "flow_review": {"episode_id": f"ep-{self.node_id}"},
                "idempotency_key": f"idem-{self.node_id}",
                "flow_step_key": self.node_id,
            },
            extraction_result_id=f"result-{self.node_id}",
            payload_json=payload_for_node,
        )
        return SimpleNamespace(model_dump=lambda **kw: payload_for_node)

    monkeypatch.setattr(FlowReview, "finish_review", _completed_review)

    tools, _, _, _ = get_stub_review_step_tools(
        flow,
        document_name="paper.pdf",
        include_unavailable=True,
    )
    tool_ctx = tool_context("flow_step_tool", run_config=None)

    asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract genes"})))
    asyncio.run(tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "extract GO candidates"})))
    # Supervisor intentionally omits prior-step output per supervisor guidelines.
    asyncio.run(tools[2].on_invoke_tool(tool_ctx, json.dumps({"query": "look up GO terms"})))

    assert [name for name, _ in invocations] == [
        "ask_gene_extractor_specialist",
        "ask_pdf_extraction_specialist",
        "ask_gene_ontology_specialist",
    ]
    # Step 2 (extraction) stays isolated and does not receive Step 1's output.
    assert "UNRELATED_GENE" not in invocations[1][1]
    assert "Use the document context and document tools already attached" in invocations[1][1]

    # Step 3 (GO lookup) receives a structured JSON payload with selected_inputs from Step 2 only.
    go_input_raw = invocations[2][1]
    go_input = json.loads(go_input_raw)
    assert "Use the document context and document tools already attached" not in go_input["query"]
    assert "Do not rely on, request, or receive full previous-step output" not in go_input["query"]
    assert "`selected_inputs`" in go_input["query"]

    selected_inputs = go_input["selected_inputs"]
    assert selected_inputs["source_step"] == 2
    assert selected_inputs["source_node_id"] == "n_pdf"
    assert selected_inputs["source_agent_id"] == "pdf_extraction"
    assert selected_inputs["adapter_key"] == "generic"
    assert selected_inputs["total_candidate_count"] == 4
    assert selected_inputs["returned_candidate_count"] == 4
    assert selected_inputs["candidates_truncated"] is False
    assert (
        selected_inputs["specialist_explanation"]
        == "Staged exploratory GO candidates for separate term lookup."
    )
    assert "UNRELATED_GENE" not in json.dumps(selected_inputs)
    assert "Metadata-only supporting quote" not in json.dumps(selected_inputs)
    assert [
        item["payload"]["attributes"]["suggested_term_label"]
        for item in selected_inputs["candidates"]
    ] == [candidate["suggested_term_label"] for candidate in four_candidates]
    assert [item["validation_guidance"] for item in selected_inputs["candidates"]] == [
        candidate["validation_guidance"] for candidate in four_candidates
    ]

    # Feed the exact runtime handoff into the real Alliance GOTermResultEnvelope compact runtime.
    go_schema = resolve_output_schema("GOTermResultEnvelope")
    assert go_schema is not None
    compact_runtime = runtime_for_schema(
        None,
        result_schema=go_schema,
        input_text=go_input_raw,
    )
    assert compact_runtime is not None
    request_id, contract = next(iter(compact_runtime.contracts.items()))
    assert contract.request.selected_inputs == selected_inputs

    quickgo_responses = [
        (
            "https://www.ebi.ac.uk/QuickGO/services/ontology/go/search?query=locomotor+response+to+ethanol",
            {
                "status": "ok",
                "returned_count": 1,
                "data": [
                    {
                        "id": "GO:0045471",
                        "name": "response to ethanol",
                        "aspect": "biological_process",
                        "definition": {"text": "Any process that results in a change in state or activity as a result of an ethanol stimulus."},
                    }
                ],
            },
        ),
        (
            "https://www.ebi.ac.uk/QuickGO/services/ontology/go/search?query=gravitaxis+behavior",
            {
                "status": "ok",
                "returned_count": 2,
                "data": [
                    {
                        "id": "GO:0042331",
                        "name": "phototaxis",
                        "aspect": "biological_process",
                    },
                    {
                        "id": "GO:0048060",
                        "name": "gravitaxis",
                        "aspect": "biological_process",
                        "definition": {"text": "The directed movement of a motile cell or organism in response to gravity."},
                    },
                ],
            },
        ),
        (
            "https://www.ebi.ac.uk/QuickGO/services/ontology/go/search?query=pigment+granule+assembly",
            {
                "status": "ok",
                "returned_count": 1,
                "data": [
                    {
                        "id": "GO:0048066",
                        "name": "developmental pigmentation",
                        "aspect": "biological_process",
                    }
                ],
            },
        ),
        (
            "https://www.ebi.ac.uk/QuickGO/services/ontology/go/search?query=unmapped+synthetic+process+label",
            {
                "status": "not_found",
                "returned_count": 0,
                "data": [],
            },
        ),
    ]
    recorded_refs: list[list[str]] = []
    for idx, (url, payload) in enumerate(quickgo_responses, start=1):
        captured = compact_runtime.adapter(
            contract,
            "quickgo_api_call",
            {"url": url},
            payload,
        )
        refs = compact_runtime.workspace.record_lookup(
            request_id,
            call_id=f"quickgo-{idx}",
            attempt=captured.attempt,
            records=captured.records,
            source_payload=payload,
        )
        recorded_refs.append(refs)

    assembled = compact_runtime.assemble(
        {
            "request_id": request_id,
            "status": "unresolved",
            "explanation": (
                "Resolved two GO terms, retained an ambiguous gravitaxis candidate for curator review, "
                "and left one unmapped candidate unresolved. Term lookup is separate from annotation approval."
            ),
            "candidates": [
                {
                    "record_ref": recorded_refs[0][0],
                    "disposition": "selected",
                    "explanation": "Matches ethanol-response behavioral process.",
                },
                {
                    "record_ref": recorded_refs[1][1],
                    "disposition": "plausible",
                    "explanation": "Plausible gravitaxis term; assay did not separate climbing from gravity sensing.",
                },
                {
                    "record_ref": recorded_refs[2][0],
                    "disposition": "selected",
                    "explanation": "Matches pigmentation process.",
                },
            ],
            "slots": {},
            "scientific": {
                "query_summary": "Searched QuickGO for all four saved GO candidates.",
                "not_found_inputs": [
                    "/candidates/3/payload/attributes/suggested_term_label",
                ],
            },
        }
    )

    assert len(assembled.lookup_attempts) == 4
    assert [row.go_id for row in assembled.results] == ["GO:0045471", "GO:0048066"]
    assert assembled.not_found == ["unmapped synthetic process label"]
    plausible_values = [
        item.value
        for item in assembled.candidates
        if item.details["scientific_assessment"]["disposition"] == "plausible"
    ]
    assert plausible_values == ["GO:0048060"]


def test_saved_artifact_handoff_respects_empty_preceding_extraction_and_page_limit(monkeypatch):
    """Empty preceding extraction binds cleanly without leaking earlier steps; large sets obey page cap."""
    executor = _executor_module()
    earlier_gene_step = {
        "step": 1,
        "node_id": "n_gene",
        "agent_id": "gene_extractor",
        "agent_name": "Gene Extraction Agent",
        "candidate": SimpleNamespace(
            adapter_key="gene",
            payload_json=_gene_envelope("EARLIER_GENE"),
        ),
    }
    empty_pdf_step = {
        "step": 2,
        "node_id": "n_pdf",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "candidate": SimpleNamespace(
            adapter_key="generic",
            payload_json={
                "envelope_id": "env-empty-1",
                "domain_pack_id": "generic",
                "status": "extracted",
                "specialist_explanation": "No experimental candidates were supported.",
                "extracted_objects": [],
            },
        ),
    }

    empty_handoff = executor._build_flow_step_saved_artifact_handoff(
        completed_steps=[earlier_gene_step, empty_pdf_step],
        user_id="curator-1",
        document_id="11111111-1111-1111-1111-111111111111",
    )
    assert empty_handoff is not None
    assert empty_handoff["source_step"] == 2
    assert empty_handoff["total_candidate_count"] == 0
    assert empty_handoff["returned_candidate_count"] == 0
    assert empty_handoff["candidates_truncated"] is False
    assert empty_handoff["candidates"] == []
    assert "EARLIER_GENE" not in json.dumps(empty_handoff)

    # Large candidate lists respect FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES and
    # disclose partial coverage in the step prompt.
    monkeypatch.setenv("FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES", "2")
    many_candidates_step = {
        "step": 3,
        "node_id": "n_pdf_many",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "candidate": SimpleNamespace(
            adapter_key="generic",
            payload_json=_generic_go_candidate_envelope(
                [
                    {
                        "source_label": f"gene{i}",
                        "label": f"gene{i} — process {i}",
                        "suggested_term_label": f"process {i}",
                        "proposed_claim": f"claim {i}",
                        "validation_guidance": f"guidance {i}",
                    }
                    for i in range(4)
                ]
            ),
        ),
    }
    capped_handoff = executor._build_flow_step_saved_artifact_handoff(
        completed_steps=[many_candidates_step],
        user_id="curator-1",
        document_id="11111111-1111-1111-1111-111111111111",
    )
    assert capped_handoff is not None
    assert capped_handoff["total_candidate_count"] == 4
    assert capped_handoff["returned_candidate_count"] == 2
    assert capped_handoff["candidates_truncated"] is True
    assert "specialist_explanation" not in capped_handoff
    assert len(capped_handoff["candidates"]) == 2
    truncation_prompt = executor._build_flow_step_query(
        flow=_make_flow([_agent_node("n_go", "gene_ontology")]),
        node_data={"step_goal": "Look up GO terms."},
        step_number=4,
        agent_name="GO Term Lookup Agent",
        user_query=None,
        document_id=None,
        document_name=None,
        requires_document=False,
        saved_artifact_handoff=capped_handoff,
    )
    assert "Only 2 of 4 saved candidates were supplied" in truncation_prompt
    assert "partial coverage" in truncation_prompt


def test_saved_artifact_handoff_binds_only_immediate_predecessor_and_guards_non_batchable():
    """Handoff never skips intervening steps and guards batchable=False single-target validators."""
    executor = _executor_module()
    two_gene_envelope = {
        "envelope_id": "env-two-genes",
        "domain_pack_id": "gene",
        "status": "extracted",
        "specialist_explanation": "Staged alpha1 and beta2 genes from experimental assays.",
        "extracted_objects": [
            {
                "object_id": "gene-1",
                "object_type": "gene_mention_evidence",
                "object_role": "curatable_unit",
                "status": "extracted",
                "payload": {"gene_symbol": "alpha1"},
            },
            {
                "object_id": "gene-2",
                "object_type": "gene_mention_evidence",
                "object_role": "curatable_unit",
                "status": "extracted",
                "payload": {"gene_symbol": "beta2"},
            },
        ],
    }
    one_gene_step = {
        "step": 1,
        "node_id": "n_gene",
        "agent_id": "gene_extractor",
        "agent_name": "Gene Extraction Agent",
        "candidate": SimpleNamespace(adapter_key="gene", payload_json=_gene_envelope("alpha1")),
    }
    two_gene_step = {
        "step": 1,
        "node_id": "n_gene",
        "agent_id": "gene_extractor",
        "agent_name": "Gene Extraction Agent",
        "candidate": SimpleNamespace(adapter_key="gene", payload_json=two_gene_envelope),
    }
    intervening_non_envelope_step = {
        "step": 2,
        "node_id": "n_go",
        "agent_id": "gene_ontology",
        "agent_name": "GO Term Lookup Agent",
        "output": json.dumps({"status": "resolved", "results": []}),
        "candidate": None,
        "validated_candidate": None,
    }

    # Step 1 extraction -> Step 2 non-envelope step -> Step 3 validator: must NOT skip back to Step 1.
    assert (
        executor._build_flow_step_saved_artifact_handoff(
            completed_steps=[one_gene_step, intervening_non_envelope_step],
            user_id="curator-1",
            document_id="11111111-1111-1111-1111-111111111111",
            allow_multiple_candidates=True,
        )
        is None
    )

    # Single-target (batchable=False, e.g. go_annotations_lookup / orthologs_lookup)
    # withholds >1 candidate collections explicitly instead of dropping into no-handoff prose.
    withheld_handoff = executor._build_flow_step_saved_artifact_handoff(
        completed_steps=[two_gene_step],
        user_id="curator-1",
        document_id="11111111-1111-1111-1111-111111111111",
        allow_multiple_candidates=False,
    )
    assert withheld_handoff is not None
    assert withheld_handoff["source_step"] == 1
    assert withheld_handoff["source_agent_id"] == "gene_extractor"
    assert withheld_handoff["total_candidate_count"] == 2
    assert withheld_handoff["returned_candidate_count"] == 0
    assert withheld_handoff["candidates_truncated"] is True
    assert withheld_handoff["candidates_withheld_reason"] == "single_target_step_multiple_candidates"
    assert withheld_handoff["candidates"] == []
    assert "specialist_explanation" not in withheld_handoff
    assert "alpha1" not in json.dumps(withheld_handoff)
    assert "beta2" not in json.dumps(withheld_handoff)
    withheld_prompt = executor._build_flow_step_query(
        flow=_make_flow([_agent_node("n_go_ann", "go_annotations")]),
        node_data={"step_goal": "Look up GO annotations."},
        step_number=2,
        agent_name="Gene GO Annotations Agent",
        user_query=None,
        document_id=None,
        document_name=None,
        requires_document=False,
        saved_artifact_handoff=withheld_handoff,
    )
    assert "saved 2 candidates, but this step accepts at most one target" in withheld_prompt
    assert "single-target cardinality limitation explicitly" in withheld_prompt
    assert "Do not rely on, request, or receive full previous-step output" not in withheld_prompt

    # Single-target (batchable=False) still binds cleanly when preceding extraction saved 1 candidate.
    single_handoff = executor._build_flow_step_saved_artifact_handoff(
        completed_steps=[one_gene_step],
        user_id="curator-1",
        document_id="11111111-1111-1111-1111-111111111111",
        allow_multiple_candidates=False,
    )
    assert single_handoff is not None
    assert single_handoff["total_candidate_count"] == 1
    assert single_handoff["candidates_truncated"] is False
    assert "candidates_withheld_reason" not in single_handoff
    assert single_handoff["candidates"][0]["payload"]["gene_symbol"] == "alpha1"

    # Real shipped Alliance package metadata: orthologs and go_annotations are non-batchable;
    # gene_ontology_lookup is batchable.
    from src.lib.config.agent_loader import get_agent_definition
    from src.lib.agent_studio.catalog_service import get_agent_metadata

    orthologs_def = get_agent_definition("orthologs_lookup")
    assert orthologs_def is not None
    assert orthologs_def.supervisor_routing.batchable is False
    go_annotations_def = get_agent_definition("go_annotations_lookup")
    assert go_annotations_def is not None
    assert go_annotations_def.supervisor_routing.batchable is False
    go_lookup_def = get_agent_definition("gene_ontology_lookup")
    assert go_lookup_def is not None
    assert go_lookup_def.supervisor_routing.batchable is True
    with patch("src.lib.agent_studio.catalog_service._get_db_agent_row", return_value=None):
        orthologs_meta = get_agent_metadata("orthologs_lookup")
        go_lookup_meta = get_agent_metadata("gene_ontology_lookup")
    assert orthologs_meta["supervisor"]["batchable"] is False
    assert go_lookup_meta["supervisor"]["batchable"] is True

    # Canonical schema classification for standalone validation steps.
    assert executor._is_standalone_validation_flow_step(
        {"category": "Custom", "requires_document": False, "output_schema_key": "GOTermResultEnvelope"}
    )
    assert not executor._is_standalone_validation_flow_step(
        {"category": "Validation", "requires_document": True, "output_schema_key": "GOTermResultEnvelope"}
    )
    assert not executor._is_standalone_validation_flow_step(
        {"category": "Validation", "requires_document": False, "output_schema_key": "PdfExtractionResultEnvelope"}
    )
    assert not executor._is_standalone_validation_flow_step(
        {"category": "Validation", "requires_document": False, "output_schema_key": None}
    )
    assert executor._standalone_validation_step_allows_multiple_candidates(
        {"supervisor": {"enabled": True, "batchable": True}}
    )
    assert not executor._standalone_validation_step_allows_multiple_candidates(
        {"supervisor": {"enabled": True, "batchable": False}}
    )
    assert not executor._standalone_validation_step_allows_multiple_candidates(
        {"supervisor": {"enabled": True}}
    )


def test_saved_artifact_handoff_fails_explicitly_on_missing_or_stale_selected_projection(
    monkeypatch,
):
    """Envelopes with validation_history must fail explicitly rather than falling back to unreviewed data."""
    from src.lib.openai_agents.result_inspection_views import InspectionViewUnavailable
    from src.lib.validation_history.store import SelectionNotReady
    import src.lib.validation_history.projection as projection_module

    executor = _executor_module()
    reviewed_step = {
        "step": 5,
        "node_id": "n_pdf",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "validated_candidate": SimpleNamespace(
            adapter_key="generic",
            payload_json={
                "envelope_id": "env-reviewed-err",
                "domain_pack_id": "generic",
                "status": "validated",
                "metadata": {
                    "validation_history": {
                        "artifact_id": "artifact-err",
                        "session_id": "session-err",
                    }
                },
                "extracted_objects": [
                    {
                        "object_id": "generic-object-1",
                        "object_type": "generic_object",
                        "object_role": "generic_extracted_object",
                        "status": "extracted",
                        "payload": {"label": "unreviewed candidate"},
                    }
                ],
            },
        ),
    }

    # Missing selected publication raises InspectionViewUnavailable instead of falling back.
    monkeypatch.setattr(
        projection_module,
        "latest_publication_reference",
        lambda scope, artifact_id: None,
    )
    with pytest.raises(InspectionViewUnavailable, match="awaiting explicit review"):
        executor._build_flow_step_saved_artifact_handoff(
            completed_steps=[reviewed_step],
            user_id="curator-1",
            document_id="11111111-1111-1111-1111-111111111111",
        )

    # Stale projection (SelectionNotReady) raises InspectionViewUnavailable instead of falling back.
    monkeypatch.setattr(
        projection_module,
        "latest_publication_reference",
        lambda scope, artifact_id: {"artifact_id": artifact_id, "fact_id": "fact-stale"},
    )
    def _raise_stale(*_args, **_kwargs):
        raise SelectionNotReady("Published projection is no longer current")
    monkeypatch.setattr(
        projection_module,
        "read_current_projection_with_reasons",
        _raise_stale,
    )
    with pytest.raises(InspectionViewUnavailable, match="requires refresh"):
        executor._build_flow_step_saved_artifact_handoff(
            completed_steps=[reviewed_step],
            user_id="curator-1",
            document_id="11111111-1111-1111-1111-111111111111",
        )

    # Zero-obligation empty extraction carrying metadata.validation_history with
    # validation_review={"ready": True} and latest_publication_reference -> None
    # hands off candidates=[] cleanly instead of failing on negative papers.
    empty_reviewed_step = {
        "step": 5,
        "node_id": "n_pdf_empty",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "validation_review": {"episode_id": "ep-empty", "ready": True, "set_aside_record_target_ids": []},
        "validated_candidate": SimpleNamespace(
            adapter_key="generic",
            payload_json={
                "envelope_id": "env-empty-reviewed",
                "domain_pack_id": "generic",
                "status": "validated",
                "metadata": {
                    "validation_history": {
                        "artifact_id": "artifact-empty",
                        "session_id": "session-empty",
                    }
                },
                "extracted_objects": [
                    {
                        "object_id": "meta-only-1",
                        "object_type": "evidence_quote",
                        "object_role": "metadata_only",
                        "status": "extracted",
                        "payload": {"quote": "Metadata-only note"},
                    }
                ],
            },
        ),
    }
    monkeypatch.setattr(
        projection_module,
        "latest_publication_reference",
        lambda scope, artifact_id: None,
    )
    empty_handoff = executor._build_flow_step_saved_artifact_handoff(
        completed_steps=[empty_reviewed_step],
        user_id="curator-1",
        document_id="11111111-1111-1111-1111-111111111111",
    )
    assert empty_handoff is not None
    assert empty_handoff["total_candidate_count"] == 0
    assert empty_handoff["returned_candidate_count"] == 0
    assert empty_handoff["candidates"] == []

    # Unready empty review STILL raises InspectionViewUnavailable.
    unready_empty_step = {
        **empty_reviewed_step,
        "validation_review": {"episode_id": "ep-empty", "ready": False, "set_aside_record_target_ids": []},
    }
    with pytest.raises(InspectionViewUnavailable, match="awaiting explicit review"):
        executor._build_flow_step_saved_artifact_handoff(
            completed_steps=[unready_empty_step],
            user_id="curator-1",
            document_id="11111111-1111-1111-1111-111111111111",
        )

    # Stale projection (SelectionNotReady) STILL raises even on an empty envelope.
    monkeypatch.setattr(
        projection_module,
        "latest_publication_reference",
        lambda scope, artifact_id: {"artifact_id": artifact_id, "fact_id": "fact-empty-stale"},
    )
    monkeypatch.setattr(
        projection_module,
        "read_current_projection_with_reasons",
        _raise_stale,
    )
    with pytest.raises(InspectionViewUnavailable, match="requires refresh"):
        executor._build_flow_step_saved_artifact_handoff(
            completed_steps=[empty_reviewed_step],
            user_id="curator-1",
            document_id="11111111-1111-1111-1111-111111111111",
        )


@pytest.mark.parametrize(
    ("batchable", "max_candidates", "expected_coverage"),
    [
        (
            True,
            "2",
            {
                "total_candidate_count": 4,
                "returned_candidate_count": 2,
                "candidates_truncated": True,
            },
        ),
        (
            False,
            "100",
            {
                "total_candidate_count": 4,
                "returned_candidate_count": 0,
                "candidates_truncated": True,
                "candidates_withheld_reason": "single_target_step_multiple_candidates",
            },
        ),
    ],
)
def test_standalone_validation_step_surfaces_input_coverage_on_receipt_and_completed_step(
    monkeypatch,
    batchable,
    max_candidates,
    expected_coverage,
):
    """Truncated or withheld handoffs surface runtime-owned input coverage on step state and supervisor receipt."""
    from src.lib.validation_review.flow import FlowReview

    executor = _executor_module()
    monkeypatch.setenv("FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES", max_candidates)
    four_candidates_payload = _generic_go_candidate_envelope(
        [
            {
                "source_label": f"gene{i}",
                "label": f"gene{i} — process {i}",
                "suggested_term_label": f"process {i}",
                "proposed_claim": f"claim {i}",
                "validation_guidance": f"guidance {i}",
            }
            for i in range(4)
        ]
    )
    registry_entries = {
        "pdf_extraction": {
            "name": "General PDF Extraction Agent",
            "description": "Extract structured candidates from paper",
            "category": "Extraction",
            "subcategory": "Document Extraction",
            "requires_document": True,
            "required_params": [],
            "output_schema_key": None,
            "is_active": True,
            "visible": True,
            "produces_flow_artifacts": True,
            "curation": {"adapter_key": "generic"},
            "supervisor": {"enabled": True},
        },
        "gene_ontology": {
            "name": "GO Term Lookup Agent",
            "description": "Look up GO terms",
            "category": "Validation",
            "subcategory": "Data Validation",
            "requires_document": False,
            "required_params": [],
            "output_schema_key": "GOTermResultEnvelope",
            "is_active": True,
            "visible": True,
            "produces_flow_artifacts": True,
            "curation": None,
            "supervisor": {"enabled": True, "batchable": batchable},
        },
    }
    monkeypatch.setattr(
        executor,
        "_resolve_flow_agent_entry",
        lambda agent_id, **_kw: registry_entries.get(agent_id),
    )
    monkeypatch.setattr(
        executor,
        "get_agent_by_id",
        lambda agent_id, **_kw: MagicMock(spec=Agent, instructions=f"Base:{agent_id}"),
    )
    monkeypatch.setattr(executor, "capture_source_document", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "src.lib.validation_review.flow_steps.claim",
        lambda *a, **kw: {"claimed": True, "step_id": "fixture-step-cov"},
    )
    monkeypatch.setattr("src.lib.validation_review.flow_steps.stop", lambda *a, **kw: None)

    async def _completed_review(self):
        self.record = SimpleNamespace(
            metadata={
                "flow_review": {"episode_id": "ep-cov"},
                "idempotency_key": "idem-cov",
                "flow_step_key": self.node_id,
            },
            extraction_result_id="result-cov",
            payload_json=four_candidates_payload,
        )
        return SimpleNamespace(model_dump=lambda **kw: four_candidates_payload)

    monkeypatch.setattr(FlowReview, "finish_review", _completed_review)

    def _make_streaming_tool(agent, tool_name, tool_description, specialist_name, **_kwargs):
        @function_tool(name_override=tool_name, description_override=tool_description)
        async def _tool(query: str) -> str:
            if tool_name == "ask_pdf_extraction_specialist":
                return json.dumps(four_candidates_payload)
            return (
                "GOTermResultEnvelope validator result: status=resolved.\n"
                + json.dumps(
                    {
                        "unit": "validator_decision",
                        "status": "resolved",
                        "output_complete": True,
                        "candidate_count": 2,
                    }
                )
            )

        return _tool

    monkeypatch.setattr(executor, "_create_streaming_tool", _make_streaming_tool)

    flow = _make_flow(
        [
            _task_input_node("Extract candidates and validate them."),
            _agent_node("n_pdf", "pdf_extraction", display_name="General PDF Extraction Agent"),
            _agent_node("n_go", "gene_ontology", display_name="GO Term Lookup Agent"),
        ]
    )
    tools, _, _, execution_state = get_stub_review_step_tools(
        flow,
        document_name="paper.pdf",
        include_unavailable=True,
    )
    tool_ctx = tool_context("flow_step_tool", run_config=None)

    asyncio.run(tools[0].on_invoke_tool(tool_ctx, json.dumps({"query": "extract"})))
    receipt_text = asyncio.run(tools[1].on_invoke_tool(tool_ctx, json.dumps({"query": "lookup"})))

    assert execution_state["completed_steps"][-1]["saved_artifact_input_coverage"] == expected_coverage
    header, receipt_json_text = receipt_text.split("\n", 1)
    assert header == "GOTermResultEnvelope validator result: status=resolved."
    receipt_payload = json.loads(receipt_json_text)
    assert receipt_payload["saved_artifact_input_coverage"] == expected_coverage


def test_validator_coverage_rejects_prose_after_json():
    receipt = 'FixtureResult validator result: status=unresolved.\n{"status":"unresolved"}\nReminder'
    coverage = {"total_candidate_count": 4, "returned_candidate_count": 2, "candidates_truncated": True}
    with pytest.raises(ValueError):
        _executor_module()._attach_saved_artifact_input_coverage_to_result(receipt, coverage)


def test_saved_artifact_handoff_reads_selected_projection_and_marks_set_aside(monkeypatch):
    """Reviewed preceding extractions hand off accepted values and preserve set-aside status."""
    from src.schemas.domain_envelope import DomainEnvelope
    import src.lib.validation_history.projection as projection_module

    executor = _executor_module()
    raw_envelope = {
        "envelope_id": "env-reviewed-1",
        "domain_pack_id": "generic",
        "status": "validated",
        "metadata": {
            "validation_history": {
                "artifact_id": "artifact-1",
                "session_id": "session-1",
            }
        },
        "extracted_objects": [
            {
                "object_id": "generic-object-1",
                "object_type": "generic_object",
                "object_role": "curatable_unit",
                "status": "extracted",
                "payload": {"label": "raw unreviewed label"},
                "metadata": {"validation_history": {"target_id": "target-1"}},
            }
        ],
    }
    published_envelope = DomainEnvelope.model_validate(
        {
            "envelope_id": "env-reviewed-1",
            "domain_pack_id": "generic",
            "status": "validated",
            "extracted_objects": [
                {
                    "object_id": "generic-object-1",
                    "object_type": "generic_object",
                    "object_role": "curatable_unit",
                    "status": "validated",
                    "payload": {"label": "accepted reviewed label"},
                    "metadata": {"validation_history": {"target_id": "target-1"}},
                }
            ],
        }
    )
    monkeypatch.setattr(
        projection_module,
        "latest_publication_reference",
        lambda scope, artifact_id: {"artifact_id": artifact_id, "fact_id": "fact-1"},
    )
    monkeypatch.setattr(
        projection_module,
        "read_current_projection_with_reasons",
        lambda scope, reference, *, reasons=False: (
            published_envelope,
            {},
            {},
            set(),
            {"target-1"},
        ),
    )

    handoff = executor._build_flow_step_saved_artifact_handoff(
        completed_steps=[
            {
                "step": 5,
                "node_id": "n_pdf",
                "agent_id": "pdf_extraction",
                "agent_name": "General PDF Extraction Agent",
                "validated_candidate": SimpleNamespace(
                    adapter_key="generic",
                    payload_json=raw_envelope,
                ),
            }
        ],
        user_id="curator-1",
        document_id="11111111-1111-1111-1111-111111111111",
    )
    assert handoff is not None
    assert handoff["candidates"] == [
        {
            "object_ref": "generic-object-1",
            "object_type": "generic_object",
            "status": "validated",
            "payload": {"label": "accepted reviewed label"},
            "review_status": "set aside",
        }
    ]

