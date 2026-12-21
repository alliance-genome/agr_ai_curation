"""Unit and integration tests for Gemini Decision 2 Validation Fast-Path (KANBAN-2340).

All Decisions model responses are mocked; zero coded scientific oracles.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
from typing import Any, Mapping, Sequence
from unittest.mock import patch

import pytest

from src.lib.config.schema_discovery import get_agent_schema
from src.lib.domain_packs.compact_runtime import runtime_for_schema
from src.lib.domain_packs.validation_fast_path import (
    ASSESS_CUSTOM_CHOICE,
    ASSESS_PLAUSIBLE_CHOICE,
    ASSESS_SELECTED_MATCH_CHOICE,
    CUSTOM_REASON_CHOICE,
    ESCALATE_WINNER_CHOICE,
    FAST_PATH_EVENT_TYPE,
    _sum_usage,
    load_fast_path_thresholds,
    screen_fast_path_requests,
)
from src.lib.domain_packs.validation_prefetch import (
    PrefetchRecord,
    PrefetchStore,
    active_prefetch_store,
)
from src.lib.domain_packs.validator_dispatch import (
    ValidatorDispatchJob,
    ValidatorRuntimeContext,
    _ValidatorRunGroup,
    _execute_validator_run_group_uncaptured,
    _validator_result_finalization_feedback,
)
from src.lib.openai_agents.config import (
    get_validation_fast_path_min_winner_match,
    get_validation_fast_path_mode,
)
from src.lib.validation_review.decisions_transport import (
    DecisionsCallResult,
    QuickCheckProviderError,
    encode_gemini_questions,
)
from src.schemas.domain_validator import (
    DomainValidationRequest,
    DomainValidatorResultBase,
    ValidationTarget,
    ValidatorAgentRef,
)


# ---------------------------------------------------------------------------
# Helpers & fake Decisions transport
# ---------------------------------------------------------------------------


class _FakeDecisionsTransport:
    """Deterministic mock GeminiDecisionsTransport responding by question structure."""

    provider = "gemini"
    model = "gemini-decision-2"

    def __init__(self, responder):
        self._responder = responder
        self.calls: list[dict[str, Any]] = []
        self.enter_count = 0
        self.exit_count = 0

    async def __aenter__(self):
        self.enter_count += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exit_count += 1
        return None

    async def ask(
        self,
        *,
        input_text: str,
        questions: Sequence[Mapping[str, Any]],
        cache_key: str | None = None,
    ) -> DecisionsCallResult:
        # Enforce live Gemini Decisions API question-ID and schema constraints on every call.
        encode_gemini_questions(questions)
        self.calls.append({"input_text": input_text, "questions": list(questions)})
        return self._responder(input_text, list(questions))


def _clear_winner_responder(
    *,
    winner_label: str = "R1",
    winner_match: float = 0.99,
    other_match: float = 0.02,
    winner_choice: float = 0.98,
    conflict: float = 0.01,
    risk: float = 0.01,
    corroborated: float = 0.98,
    reason_id: str | None = None,
    reason_prob: float = 0.95,
    exclusion_id: str = "excluded_different_identity",
    assess_override: Mapping[str, str] | None = None,
    risk_overrides: Mapping[str, float] | None = None,
    reversed_overrides: Mapping[str, Any] | None = None,
    drop_question: str | None = None,
    refuse_question: str | None = None,
):
    """Build a responder answering every question cleanly, with optional per-test overrides."""
    def _respond(input_text: str, questions: list[dict[str, Any]]) -> DecisionsCallResult:
        envelope = json.loads(input_text)
        cands = envelope["candidates"]
        is_reversed = len(cands) >= 2 and cands[0]["candidate_id"] != "R1"
        if len(cands) == 1:
            # Detect reversed order on K=1 by whether winner choices start with escalate.
            winner_q = next(q for q in questions if q["name"] == "winner")
            is_reversed = winner_q["choices"][0]["value"] == ESCALATE_WINNER_CHOICE
        ov = reversed_overrides if (is_reversed and reversed_overrides) else {}

        eff_winner = ov.get("winner_label", winner_label)
        eff_winner_match = ov.get("winner_match", winner_match)
        eff_other_match = ov.get("other_match", other_match)
        eff_winner_choice = ov.get("winner_choice", winner_choice)
        eff_conflict = ov.get("conflict", conflict)
        eff_risk = ov.get("risk", risk)
        eff_corrob = ov.get("corroborated", corroborated)
        eff_reason_id = ov.get("reason_id", reason_id)
        eff_reason_prob = ov.get("reason_prob", reason_prob)
        eff_drop = ov.get("drop_question", drop_question)
        eff_refuse = ov.get("refuse_question", refuse_question)

        answers: list[dict[str, Any]] = []
        for q in questions:
            name = q["name"]
            if name == eff_drop:
                continue
            if name == eff_refuse:
                answers.append({"name": name, "type": "refusal"})
                continue
            if name.startswith("match__"):
                lbl = name.split("__", 1)[1]
                prob = eff_winner_match if lbl == eff_winner else eff_other_match
                answers.append({"name": name, "type": "predicate", "probability": prob})
            elif name.startswith("conflict__"):
                lbl = name.split("__", 1)[1]
                prob = eff_conflict if lbl == eff_winner else 0.90
                answers.append({"name": name, "type": "predicate", "probability": prob})
            elif name.startswith("risk__"):
                key = name.split("__", 1)[1]
                prob = (risk_overrides or {}).get(key, eff_risk)
                answers.append({"name": name, "type": "predicate", "probability": prob})
            elif name == "corroborated":
                answers.append({"name": name, "type": "predicate", "probability": eff_corrob})
            elif name == "winner":
                choices = [c["value"] for c in q["choices"]]
                other_share = (1.0 - eff_winner_choice) / max(1, len(choices) - 1)
                answers.append(
                    {
                        "name": name,
                        "type": "choice",
                        "probabilities": [
                            {
                                "value": c,
                                "probability": eff_winner_choice if c == eff_winner else other_share,
                            }
                            for c in choices
                        ],
                    }
                )
            elif name == "reason":
                choices = [c["value"] for c in q["choices"]]
                pick = eff_reason_id or next(
                    c for c in sorted(choices) if c != CUSTOM_REASON_CHOICE
                )
                other_share = (1.0 - eff_reason_prob) / max(1, len(choices) - 1)
                answers.append(
                    {
                        "name": name,
                        "type": "choice",
                        "probabilities": [
                            {
                                "value": c,
                                "probability": eff_reason_prob if c == pick else other_share,
                            }
                            for c in choices
                        ],
                    }
                )
            elif name.startswith("assess__"):
                lbl = name.split("__", 1)[1]
                choices = [c["value"] for c in q["choices"]]
                eff_assess_override = ov.get("assess_override", assess_override)
                if eff_assess_override and lbl in eff_assess_override:
                    pick = eff_assess_override[lbl]
                elif lbl == eff_winner:
                    pick = ASSESS_SELECTED_MATCH_CHOICE
                else:
                    pick = exclusion_id
                other_share = (1.0 - 0.92) / max(1, len(choices) - 1)
                answers.append(
                    {
                        "name": name,
                        "type": "choice",
                        "probabilities": [
                            {
                                "value": c,
                                "probability": 0.92 if c == pick else other_share,
                            }
                            for c in choices
                        ],
                    }
                )
        return DecisionsCallResult(
            answers=answers,
            usage={"input": 400, "cached_input": 100, "cache_write_input": 0, "output": 40},
            request_id="goog-req-1",
        )

    return _respond


def _make_request(
    *,
    request_id: str = "req-1",
    binding_id: str = "test.binding",
    agent_id: str = "gene_validation",
    selected_inputs: dict[str, Any] | None = None,
    expected_result_fields: dict[str, str] | None = None,
    optional_result_fields: dict[str, str] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> DomainValidationRequest:
    return DomainValidationRequest(
        request_id=request_id,
        validator_binding_id=binding_id,
        validator_agent=ValidatorAgentRef(package_id="agr.alliance", agent_id=agent_id),
        target=ValidationTarget(
            domain_pack_id="agr.alliance.disease",
            object_id=f"obj-{request_id}",
            object_type="DiseaseAnnotation",
            field_path="subject",
            input_values=dict(selected_inputs or {}),
            expected_fields=list((expected_result_fields or {}).keys()),
        ),
        selected_inputs=dict(selected_inputs or {}),
        expected_result_fields=dict(expected_result_fields or {}),
        optional_result_fields=dict(optional_result_fields or {}),
        evidence=list(evidence or []),
    )


def _patch_transport(monkeypatch, transport: _FakeDecisionsTransport):
    import src.lib.domain_packs.validation_fast_path as fp_mod

    monkeypatch.setattr(fp_mod, "_build_fast_path_transport", lambda **_kw: transport)
    return transport


def _capture_trace_events(monkeypatch) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []
    import src.lib.openai_agents.extraction_trace_events as trace_mod

    monkeypatch.setattr(
        trace_mod,
        "write_extraction_trace_event",
        lambda **kwargs: captured.append(deepcopy(kwargs)),
    )
    return captured


# ---------------------------------------------------------------------------
# 1. Config validation tests
# ---------------------------------------------------------------------------


def test_fast_path_config_rejects_invalid_mode_and_probability(monkeypatch):
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "turbo")
    with pytest.raises(ValueError, match="VALIDATION_FAST_PATH_MODE"):
        get_validation_fast_path_mode()

    monkeypatch.setenv("VALIDATION_FAST_PATH_MIN_WINNER_MATCH", "1.5")
    with pytest.raises(ValueError, match="VALIDATION_FAST_PATH_MIN_WINNER_MATCH"):
        get_validation_fast_path_min_winner_match()


# ---------------------------------------------------------------------------
# 2. Core scoring, dual-order, multi-candidate & refusal/error invariants
# ---------------------------------------------------------------------------


def test_core_k1_and_k5_clear_acceptance_and_over_cap_ineligible(monkeypatch):
    events = _capture_trace_events(monkeypatch)
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(winner_label="R2")))
    schema = get_agent_schema("GeneResultEnvelope")

    # K=5: clear winner at R2 -> all 5 records assessed (1 selected + 4 excluded).
    req_5 = _make_request(
        request_id="gene-5",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id", "gene_symbol": "gene_symbol"},
    )
    rt_5 = runtime_for_schema([req_5], result_schema=schema)
    rows_5 = [
        {"curie": f"WB:WBGene0000000{i}", "symbol": f"daf-{15 + i}", "name": f"gene {i}", "taxon": "NCBITaxon:6239", "match_type": "exact"}
        for i in range(1, 6)
    ]
    rt_5.seed_prefetched_lookup(
        ["gene-5"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16", "data_provider": "WB"},
        payload={"status": "ok", "lookup_status": "ambiguous", "data": rows_5, "coverage": {"complete": True, "result_capped": False, "returned_count": 5}},
    )
    outcomes = screen_fast_path_requests(
        requests=[req_5],
        bindings_by_request_id={"gene-5": SimpleNamespace(route_value=None)},
        compact_runtime=rt_5,
        seeded_ids={"gene-5"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )
    out = outcomes["gene-5"]
    assert out.accepted is True
    assert out.accepted_result is not None
    assert out.accepted_result.is_resolved is True
    assert out.accepted_result.resolved_values["gene_id"] == "WB:WBGene00000002"
    assert out.accepted_result.resolved_values["gene_symbol"] == "daf-17"
    assert len(out.accepted_result.candidates) == 5
    dispositions = [c.details["scientific_assessment"]["disposition"] for c in out.accepted_result.candidates]
    assert dispositions.count("selected") == 1
    assert dispositions.count("excluded") == 4
    # Dual-order made 2 calls.
    assert len(transport.calls) == 2
    assert any(e["event_type"] == FAST_PATH_EVENT_TYPE for e in events)

    # K=26: > default max_candidates=25 -> ineligible, ZERO Gemini calls.
    calls_before = len(transport.calls)
    req_26 = _make_request(
        request_id="gene-26",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt_26 = runtime_for_schema([req_26], result_schema=schema)
    rows_26 = [
        {"curie": f"WB:WBGene{i:08d}", "symbol": f"daf-{15 + i}", "name": f"gene {i}", "taxon": "NCBITaxon:6239", "match_type": "synonym"}
        for i in range(1, 27)
    ]
    rt_26.seed_prefetched_lookup(
        ["gene-26"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16", "data_provider": "WB"},
        payload={"status": "ok", "lookup_status": "ambiguous", "data": rows_26, "coverage": {"complete": True, "result_capped": False, "returned_count": 26}},
    )
    out_26 = screen_fast_path_requests(
        requests=[req_26],
        bindings_by_request_id={"gene-26": SimpleNamespace(route_value=None)},
        compact_runtime=rt_26,
        seeded_ids={"gene-26"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["gene-26"]
    assert out_26.decision == "ineligible"
    assert "candidate_count_exceeds_cap" in out_26.escalation_codes
    assert len(transport.calls) == calls_before


@pytest.mark.parametrize(
    "responder_kwargs,expected_code",
    [
        ({"reversed_overrides": {"winner_label": "R2"}}, "winner_order_disagreement"),
        ({"winner_label": ESCALATE_WINNER_CHOICE}, "winner_escalated"),
        ({"winner_match": 0.85}, "low_winner_match"),
        ({"winner_match": 0.96, "other_match": 0.60}, "insufficient_runner_up_margin"),
        ({"winner_match": 0.99, "other_match": 0.35}, "high_runner_up_match"),
        ({"winner_choice": 0.80}, "low_winner_choice"),
        ({"risk": 0.12}, "high_risk_or_conflict"),
        ({"conflict": 0.12}, "high_risk_or_conflict"),
        ({"assess_override": {"R2": ASSESS_PLAUSIBLE_CHOICE}}, "plausible_runner_up"),
        ({"reason_id": CUSTOM_REASON_CHOICE}, "custom_explanation_required"),
        ({"drop_question": "winner"}, "missing_answer"),
        ({"refuse_question": "reason"}, "refused_answer"),
        ({"reversed_overrides": {"winner_match": 0.80}}, "low_winner_match"),
    ],
)
def test_core_escalation_rules(monkeypatch, responder_kwargs, expected_code):
    _capture_trace_events(monkeypatch)
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(**responder_kwargs)))
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="esc-1",
        agent_id="gene_validation",
        selected_inputs={"mention": "Shh", "data_provider": "MGI"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["esc-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "Shh", "data_provider": "MGI"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {"curie": "MGI:98297", "symbol": "Shh", "taxon": "NCBITaxon:10090", "match_type": "exact"},
                {"curie": "MGI:99999", "symbol": "Shh2", "taxon": "NCBITaxon:10090", "match_type": "synonym"},
            ],
            "coverage": {"complete": True, "result_capped": False, "returned_count": 2},
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"esc-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"esc-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["esc-1"]
    assert out.accepted is False
    assert out.decision == "escalated"
    assert expected_code in out.escalation_codes


def test_over_input_char_budget_escalates_without_truncating(monkeypatch):
    _capture_trace_events(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MAX_INPUT_CHARS", "500")
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="big-1",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
        evidence=[{"evidence_record_id": "ev-1", "verified_quote": "x" * 2000}],
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["big-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
            "coverage": {"complete": True, "result_capped": False, "returned_count": 1},
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"big-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"big-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["big-1"]
    assert out.decision == "ineligible"
    assert "input_over_char_budget" in out.escalation_codes
    assert len(transport.calls) == 0


# ---------------------------------------------------------------------------
# 3. All 7 Alliance single-entity families + composite bypass
# ---------------------------------------------------------------------------


def test_allele_vg1_fuzzy_and_annotations_capped_and_unexplained_clue_escalate(monkeypatch):
    _capture_trace_events(monkeypatch)
    schema = get_agent_schema("AlleleResultEnvelope")

    # Case A: vg 1 fuzzy_trigram -> ineligible, 0 Gemini calls.
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    req = _make_request(
        request_id="vg1-fuzzy",
        agent_id="allele_validation",
        selected_inputs={"mention": "vg 1", "data_provider": "FB"},
        expected_result_fields={"allele_id": "allele_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["vg1-fuzzy"],
        tool_name="agr_curation_query",
        arguments={"method": "search_alleles", "allele_symbol": "vg 1", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {
                    "curie": "FB:FBal0017810",
                    "symbol": "vg[1]",
                    "taxon": "NCBITaxon:7227",
                    "match_type": "fuzzy_synonym",
                    "identity_status": "unconfirmed",
                }
            ],
            "coverage": {
                "discovered_count": 1,
                "returned_count": 1,
                "discovery_capped": False,
                "display_capped": False,
                "detail_missing_count": 0,
                "source_failed": False,
                "retrieval_method": "fuzzy_trigram",
            },
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"vg1-fuzzy": SimpleNamespace(route_value="allele")},
        compact_runtime=rt,
        seeded_ids={"vg1-fuzzy"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["vg1-fuzzy"]
    assert out.decision == "ineligible"
    assert "incomplete_or_fuzzy_allele_search" in out.escalation_codes
    assert len(transport.calls) == 0

    # Case B: annotations_capped=True -> ineligible, 0 Gemini calls.
    req_cap = _make_request(
        request_id="al-cap",
        agent_id="allele_validation",
        selected_inputs={"mention": "vg[1]", "data_provider": "FB"},
        expected_result_fields={"allele_id": "allele_id"},
    )
    rt_cap = runtime_for_schema([req_cap], result_schema=schema)
    rt_cap.seed_prefetched_lookup(
        ["al-cap"],
        tool_name="agr_curation_query",
        arguments={"method": "search_alleles", "allele_symbol": "vg[1]", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {
                    "curie": "FB:FBal0017810",
                    "symbol": "vg[1]",
                    "taxon": "NCBITaxon:7227",
                    "annotations_capped": True,
                }
            ],
            "coverage": {
                "discovered_count": 1,
                "returned_count": 1,
                "discovery_capped": False,
                "display_capped": False,
                "detail_missing_count": 0,
                "source_failed": False,
                "retrieval_method": "literal",
            },
        },
    )
    out_cap = screen_fast_path_requests(
        requests=[req_cap],
        bindings_by_request_id={"al-cap": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_cap,
        seeded_ids={"al-cap"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-cap"]
    assert out_cap.decision == "ineligible"
    assert "allele_annotations_capped" in out_cap.escalation_codes
    assert len(transport.calls) == 0

    # Case C: Literal search with unexplained_clue risk high -> escalates!
    _patch_transport(
        monkeypatch,
        _FakeDecisionsTransport(
            _clear_winner_responder(risk_overrides={"unexplained_clue": 0.85})
        ),
    )
    req_clue = _make_request(
        request_id="al-clue",
        agent_id="allele_validation",
        selected_inputs={"mention": "vg[1]", "data_provider": "FB"},
        expected_result_fields={"allele_id": "allele_id"},
        evidence=[{"evidence_record_id": "ev1", "verified_quote": "Bloomington stock #432 vg 1"}],
    )
    rt_clue = runtime_for_schema([req_clue], result_schema=schema, authenticated_groups=("MGI",))
    rt_clue.seed_prefetched_lookup(
        ["al-clue"],
        tool_name="agr_curation_query",
        arguments={"method": "search_alleles", "allele_symbol": "vg[1]", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [{"curie": "FB:FBal0017810", "symbol": "vg[1]", "taxon": "NCBITaxon:7227"}],
            "coverage": {
                "discovered_count": 1,
                "returned_count": 1,
                "discovery_capped": False,
                "display_capped": False,
                "detail_missing_count": 0,
                "source_failed": False,
                "retrieval_method": "literal",
            },
        },
    )
    out_clue = screen_fast_path_requests(
        requests=[req_clue],
        bindings_by_request_id={"al-clue": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_clue,
        seeded_ids={"al-clue"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-clue"]
    assert out_clue.decision == "escalated"
    assert "high_risk_or_conflict" in out_clue.escalation_codes

    # Case D: Clear literal search (outcome="ambiguous", corroborated >= 0.90) -> ACCEPTS with complete search_summary!
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(corroborated=0.97)))
    rt_ok = runtime_for_schema([req_clue], result_schema=schema, authenticated_groups=("MGI",))
    assert "MGI-SPECIFIC RULES (Mus musculus)" in (
        rt_ok.contracts["al-clue"].fast_path_rubric.group_rules_context or ""
    )
    rt_ok.seed_prefetched_lookup(
        ["al-clue"],
        tool_name="agr_curation_query",
        arguments={"method": "search_alleles", "allele_symbol": "vg[1]", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {"curie": "FB:FBal0017810", "symbol": "vg[1]", "taxon": "NCBITaxon:7227"},
                {"curie": "FB:FBal0017811", "symbol": "vg[2]", "taxon": "NCBITaxon:7227"},
            ],
            "coverage": {
                "discovered_count": 2,
                "returned_count": 2,
                "discovery_capped": False,
                "display_capped": False,
                "detail_missing_count": 0,
                "source_failed": False,
                "retrieval_method": "literal",
            },
        },
    )
    out_ok = screen_fast_path_requests(
        requests=[req_clue],
        bindings_by_request_id={"al-clue": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_ok,
        seeded_ids={"al-clue"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-clue"]
    assert out_ok.accepted is True
    assert out_ok.accepted_result.resolved_values["allele_id"] == "FB:FBal0017810"
    assert out_ok.accepted_result.search_summary.search_incomplete is False
    assert out_ok.accepted_result.search_summary.assessed_count == 2
    assert len(out_ok.accepted_result.allele_candidates) == 1

    # Case E1: Extractor-proposed normalized_hint via get_allele_by_id STILL requires corroboration!
    t_hint = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(corroborated=0.10)))
    req_hint = _make_request(
        request_id="al-hint",
        agent_id="allele_validation",
        selected_inputs={"mention": "vg 1", "normalized_hint": "FB:FBal0017810"},
        expected_result_fields={"allele_id": "allele_id"},
    )
    rt_hint = runtime_for_schema([req_hint], result_schema=schema)
    rt_hint.seed_prefetched_lookup(
        ["al-hint"],
        tool_name="agr_curation_query",
        arguments={"method": "get_allele_by_id", "allele_id": "FB:FBal0017810"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": {"curie": "FB:FBal0017810", "symbol": "vg[1]", "taxon": "NCBITaxon:7227"},
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )
    out_hint = screen_fast_path_requests(
        requests=[req_hint],
        bindings_by_request_id={"al-hint": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_hint,
        seeded_ids={"al-hint"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-hint"]
    assert out_hint.accepted is False
    assert out_hint.decision == "escalated"
    assert "insufficient_corroboration" in out_hint.escalation_codes
    assert any(q["name"] == "corroborated" for q in t_hint.calls[0]["questions"])

    # Case E2: Paper-printed direct CURIE in mention via get_allele_by_id accepts WITHOUT needing corroboration!
    t_id = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(corroborated=0.10)))
    req_id = _make_request(
        request_id="al-id",
        agent_id="allele_validation",
        selected_inputs={"mention": "FB:FBal0017810"},
        expected_result_fields={"allele_id": "allele_id"},
    )
    rt_id = runtime_for_schema([req_id], result_schema=schema)
    rt_id.seed_prefetched_lookup(
        ["al-id"],
        tool_name="agr_curation_query",
        arguments={"method": "get_allele_by_id", "allele_id": "FB:FBal0017810"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": {"curie": "FB:FBal0017810", "symbol": "vg[1]", "taxon": "NCBITaxon:7227"},
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )
    out_id = screen_fast_path_requests(
        requests=[req_id],
        bindings_by_request_id={"al-id": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_id,
        seeded_ids={"al-id"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-id"]
    assert out_id.accepted is True
    assert not any(q["name"] == "corroborated" for q in t_id.calls[0]["questions"])


def test_agm_data_provider_reference_ontology_cv_and_composite_families(monkeypatch):
    _capture_trace_events(monkeypatch)
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))

    # 1. AGM: identifier lookup accepts with unresolved_explanations=[]; label lookup ineligible.
    agm_schema = get_agent_schema("AgmValidationResult")
    req_agm = _make_request(
        request_id="agm-id",
        agent_id="agm_validation",
        selected_inputs={"subject_identifier": "ZFIN:ZDB-FISH-150901-1"},
        expected_result_fields={"agm_id": "agm_id"},
    )
    rt_agm = runtime_for_schema([req_agm], result_schema=agm_schema)
    rt_agm.seed_prefetched_lookup(
        ["agm-id"],
        tool_name="agr_curation_query",
        arguments={"method": "map_entity_curies_to_info", "entity_type": "agm", "entity_curies": ["ZFIN:ZDB-FISH-150901-1"]},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "ZFIN:ZDB-FISH-150901-1", "name": "AB", "taxon": "NCBITaxon:7955"}],
            "coverage": {"returned_count": 1, "requested_count": 1, "result_capped": False, "complete": True},
        },
    )
    out_agm = screen_fast_path_requests(
        requests=[req_agm],
        bindings_by_request_id={"agm-id": SimpleNamespace(route_value="agm")},
        compact_runtime=rt_agm,
        seeded_ids={"agm-id"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["agm-id"]
    assert out_agm.accepted is True
    assert out_agm.accepted_result.unresolved_explanations == []

    req_agm_lbl = _make_request(
        request_id="agm-lbl",
        agent_id="agm_validation",
        selected_inputs={"subject_label": "AB", "taxon": "NCBITaxon:7955"},
        expected_result_fields={"agm_id": "agm_id"},
    )
    rt_agm_lbl = runtime_for_schema([req_agm_lbl], result_schema=agm_schema)
    rt_agm_lbl.seed_prefetched_lookup(
        ["agm-lbl"],
        tool_name="agr_curation_query",
        arguments={"method": "map_entity_names_to_curies", "entity_type": "agm", "entity_names": ["AB"]},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "ZFIN:ZDB-FISH-150901-1", "name": "AB"}],
            "coverage": {"returned_count": 1, "requested_count": 1, "result_capped": False, "complete": True},
        },
    )
    out_agm_lbl = screen_fast_path_requests(
        requests=[req_agm_lbl],
        bindings_by_request_id={"agm-lbl": SimpleNamespace(route_value="agm")},
        compact_runtime=rt_agm_lbl,
        seeded_ids={"agm-lbl"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["agm-lbl"]
    assert out_agm_lbl.decision == "ineligible"
    assert "ineligible_lookup_method:map_entity_names_to_curies" in out_agm_lbl.escalation_codes

    # 2. Data Provider: clean accepts with mismatch_explanations=[]; mismatch warning ineligible.
    dp_schema = get_agent_schema("DataProviderValidationResult")
    req_dp = _make_request(
        request_id="dp-1",
        agent_id="data_provider_validation",
        selected_inputs={"abbreviation": "WB", "taxon_id": "NCBITaxon:6239"},
        expected_result_fields={"abbreviation": "abbreviation"},
    )
    rt_dp = runtime_for_schema([req_dp], result_schema=dp_schema)
    rt_dp.seed_prefetched_lookup(
        ["dp-1"],
        tool_name="agr_curation_query",
        arguments={"method": "get_data_provider", "abbreviation": "WB", "taxon_id": "NCBITaxon:6239"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": {
                "matches": [{"abbreviation": "WB", "taxon_id": "NCBITaxon:6239", "taxon_matches": True}],
                "candidates": [{"abbreviation": "WB", "taxon_id": "NCBITaxon:6239", "taxon_matches": True}],
            },
            "coverage": {"returned_count": 1, "candidate_count": 1, "result_capped": False, "has_mismatch": False, "complete": True},
        },
    )
    out_dp = screen_fast_path_requests(
        requests=[req_dp],
        bindings_by_request_id={"dp-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt_dp,
        seeded_ids={"dp-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["dp-1"]
    assert out_dp.accepted is True
    assert out_dp.accepted_result.mismatch_explanations == []

    # 3. Reference: accepts with optional pmid/doi and confidence=winner_match; missing optional pmid still resolves.
    ref_schema = get_agent_schema("ReferenceValidationResult")
    req_ref = _make_request(
        request_id="ref-1",
        agent_id="reference_validation",
        selected_inputs={"doi": "DOI:10.1234/example"},
        expected_result_fields={"curie": "curie"},
        optional_result_fields={"pmid": "pmid", "doi": "doi"},
    )
    rt_ref = runtime_for_schema([req_ref], result_schema=ref_schema)
    rt_ref.seed_prefetched_lookup(
        ["ref-1"],
        tool_name="agr_literature_reference_lookup",
        arguments={"method": "get_literature_reference", "identifier": "DOI:10.1234/example"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "candidate_references": [
                {
                    "reference_id": 123,
                    "curie": "AGRKB:101000000000123",
                    "title": "Example Paper",
                    "short_citation": "Doe et al., 2026",
                    "cross_references": ["DOI:10.1234/example"],
                    "pmid": None,
                    "doi": "DOI:10.1234/example",
                    "source": "literature_es",
                }
            ],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )
    out_ref = screen_fast_path_requests(
        requests=[req_ref],
        bindings_by_request_id={"ref-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt_ref,
        seeded_ids={"ref-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ref-1"]
    assert out_ref.accepted is True
    assert out_ref.accepted_result.resolved_values["curie"] == "AGRKB:101000000000123"
    assert out_ref.accepted_result.resolved_values["doi"] == "DOI:10.1234/example"
    assert "pmid" not in out_ref.accepted_result.resolved_values
    assert out_ref.accepted_result.confidence == pytest.approx(0.99)

    # 4. Ontology: accepted_prefixes, go_aspect, exact_match, multi-term enforced; disease rubric has not_the_disease.
    ont_schema = get_agent_schema("OntologyTermValidationResult")
    req_ont_bad_prefix = _make_request(
        request_id="ont-prefix",
        agent_id="ontology_term_validation",
        selected_inputs={"label": "diabetes", "ontology_family": "disease", "accepted_prefixes": ["DOID"]},
        expected_result_fields={"term_curie": "curie"},
    )
    rt_ont = runtime_for_schema([req_ont_bad_prefix], result_schema=ont_schema)
    assert any(p.key == "not_the_disease" for p in rt_ont.contracts["ont-prefix"].fast_path_rubric.risk_predicates)
    rt_ont.seed_prefetched_lookup(
        ["ont-prefix"],
        tool_name="agr_curation_query",
        arguments={"method": "search_ontology_terms", "term": "diabetes", "ontology_term_type": "DOTerm"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "MP:0000123", "name": "diabetes"}],
            "coverage": {"returned_count": 1, "limit": 25, "result_capped": False, "complete": True},
        },
    )
    out_ont = screen_fast_path_requests(
        requests=[req_ont_bad_prefix],
        bindings_by_request_id={"ont-prefix": SimpleNamespace(route_value=None)},
        compact_runtime=rt_ont,
        seeded_ids={"ont-prefix"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ont-prefix"]
    assert out_ont.decision == "escalated"
    assert "selection_rejected:unaccepted_curie_prefix" in out_ont.escalation_codes

    req_ont_multi = _make_request(
        request_id="ont-multi",
        agent_id="ontology_term_validation",
        selected_inputs={"terms": ["GO:0001", "GO:0002"]},
        expected_result_fields={"terms": "terms"},
    )
    rt_multi = runtime_for_schema([req_ont_multi], result_schema=ont_schema)
    rt_multi.seed_prefetched_lookup(
        ["ont-multi"],
        tool_name="agr_curation_query",
        arguments={"method": "get_ontology_terms", "terms": ["GO:0001", "GO:0002"]},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "GO:0001", "name": "a"}, {"curie": "GO:0002", "name": "b"}],
            "coverage": {"returned_count": 2, "result_capped": False, "complete": True},
        },
    )
    out_multi = screen_fast_path_requests(
        requests=[req_ont_multi],
        bindings_by_request_id={"ont-multi": SimpleNamespace(route_value=None)},
        compact_runtime=rt_multi,
        seeded_ids={"ont-multi"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ont-multi"]
    assert out_multi.decision == "ineligible"
    assert "multi_term_request" in out_multi.escalation_codes

    # 5. Controlled Vocabulary: active accepts; obsolete ineligible.
    cv_schema = get_agent_schema("ControlledVocabularyValidationResult")
    req_cv = _make_request(
        request_id="cv-obs",
        agent_id="controlled_vocabulary_validation",
        selected_inputs={"vocabulary": "Disease Relation", "term_name": "legacy"},
        expected_result_fields={"term_name": "term_name"},
    )
    rt_cv = runtime_for_schema([req_cv], result_schema=cv_schema)
    rt_cv.seed_prefetched_lookup(
        ["cv-obs"],
        tool_name="agr_curation_query",
        arguments={"method": "get_vocabulary_term", "vocabulary": "Disease Relation", "term_name": "legacy"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"internal_id": 10, "vocabulary": "Disease Relation", "term_name": "legacy", "obsolete": True}],
            "coverage": {"subset_requested": [], "subset_applied": False, "subset_resolution_failed": False, "result_capped": False, "complete": True},
        },
    )
    out_cv = screen_fast_path_requests(
        requests=[req_cv],
        bindings_by_request_id={"cv-obs": SimpleNamespace(route_value=None)},
        compact_runtime=rt_cv,
        seeded_ids={"cv-obs"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["cv-obs"]
    assert out_cv.decision == "ineligible"
    assert "inactive_candidate" in out_cv.escalation_codes

    # 6. Composite validators have NO fast_path_rubric -> Terra-only automatically.
    for composite_name, agent_id in (
        ("ExperimentalConditionValidationResult", "experimental_condition_validation"),
        ("RGDGOEvidencePolicyValidationResult", "rgd_go_evidence_policy_validation"),
    ):
        comp_schema = get_agent_schema(composite_name)
        comp_req = _make_request(request_id=f"comp-{agent_id}", agent_id=agent_id)
        comp_rt = runtime_for_schema([comp_req], result_schema=comp_schema)
        assert comp_rt.contracts[f"comp-{agent_id}"].fast_path_rubric is None


# ---------------------------------------------------------------------------
# 4. Dispatch seam: mixed-batch splitting, all-accepted, shadow, dedupe, bypasses
# ---------------------------------------------------------------------------


def _allow_all_tool_policies(monkeypatch, *, authorized_tools: frozenset[str] | None = None):
    import src.lib.agent_studio.catalog_service as cat_mod
    import src.lib.domain_packs.validation_prefetch as vp_mod

    monkeypatch.setattr(vp_mod, "_default_tool_policy_checker", lambda _tools: None)
    tools = (
        frozenset({"agr_curation_query", "agr_literature_reference_lookup"})
        if authorized_tools is None
        else authorized_tools
    )
    monkeypatch.setattr(
        cat_mod,
        "resolve_system_validator_fast_path_authorization",
        lambda agent_key, **_kw: (True, tools, None),
    )


def _make_gene_job(req_id: str, symbol: str, *, extra_inputs: dict[str, Any] | None = None, binding_raw: dict[str, Any] | None = None) -> ValidatorDispatchJob:
    inputs = {"mention": symbol, "data_provider": "WB", **(extra_inputs or {})}
    req = _make_request(
        request_id=req_id,
        binding_id="gene.symbol",
        agent_id="gene_validation",
        selected_inputs=inputs,
        expected_result_fields={"gene_id": "gene_id"},
    )
    agent_binding_ref = SimpleNamespace(
        package_id=req.validator_agent.package_id,
        agent_id=req.validator_agent.agent_id,
        to_dict=lambda: req.validator_agent.model_dump(mode="json"),
    )
    binding = SimpleNamespace(
        binding_id="gene.symbol",
        route_value=None,
        raw=dict(binding_raw or {}),
        batch_enabled=True,
        batch_max_size=8,
        batch_family="gene",
        validator_agent=agent_binding_ref,
        preflight_policy=None,
    )
    match = SimpleNamespace(binding=binding)
    return ValidatorDispatchJob(match=match, request=req, dispatch_context={})


def _terra_gene_result(req: DomainValidationRequest, curie: str) -> DomainValidatorResultBase:
    schema = get_agent_schema("GeneResultEnvelope")
    return schema.model_validate(
        {
            "status": "resolved",
            "request_id": req.request_id,
            "validator_binding_id": req.validator_binding_id,
            "validator_agent": req.validator_agent.model_dump(mode="json"),
            "target": req.target.model_dump(mode="json"),
            "resolved_values": {"gene_id": curie},
            "resolved_objects": [],
            "missing_expected_fields": [],
            "candidates": [],
            "lookup_attempts": [],
            "explanation": "Terra resolved.",
            "curator_message": "Terra resolved.",
        },
        context={"domain_validation_request": req},
    )


def test_mixed_batch_splitting_preserves_exact_order_and_all_accepted_skips_terra(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")

    # Prepare 8 gene jobs: 0,1,3,5,7 pass fast-path; 2,4,6 escalate (winner_match=0.60).
    escalate_symbols = {"gene2", "gene4", "gene6"}

    def _mixed_responder(input_text: str, questions: list[dict[str, Any]]) -> DecisionsCallResult:
        env = json.loads(input_text)
        mention = env["request"]["selected_inputs"]["mention"]
        if mention in escalate_symbols:
            return _clear_winner_responder(winner_match=0.60)(input_text, questions)
        return _clear_winner_responder()(input_text, questions)

    _patch_transport(monkeypatch, _FakeDecisionsTransport(_mixed_responder))

    store = PrefetchStore()
    grouped_jobs = []
    for i in range(8):
        sym = f"gene{i}"
        job = _make_gene_job(f"req-{i}", sym)
        grouped_jobs.append([job])
        store.put(
            PrefetchRecord(
                tool_id="agr_curation_query",
                arguments={"method": "search_genes", "gene_symbol": sym, "include_synonyms": True, "limit": 20, "data_provider": "WB"},
                payload={
                    "status": "ok",
                    "lookup_status": "success",
                    "data": [{"curie": f"WB:WBGene0000000{i}", "symbol": sym, "taxon": "NCBITaxon:6239"}],
                    "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
                },
                duration_ms=1.0,
                ok=True,
            )
        )

    terra_batch_received: list[list[str]] = []

    def _fake_batch_runner(jobs, *, binding):
        del binding
        terra_batch_received.append([j.request.request_id for j in jobs])
        # Return results in REVERSE order to prove merge restores exact original order!
        return [
            _terra_gene_result(j.request, f"WB:TERRA_{j.request.request_id}")
            for j in reversed(jobs)
        ]

    def _fail_single_runner(*_a, **_kw):
        raise AssertionError("Single runner should not be called when 3 items escalate")

    run_group = _ValidatorRunGroup(dedupe_group_indexes=tuple(range(8)), batch_key="gene")
    with active_prefetch_store(store):
        result = _execute_validator_run_group_uncaptured(
            run_group,
            grouped_jobs=grouped_jobs,
            agent_runner=_fail_single_runner,
            batch_runner=_fake_batch_runner,
            event_emitter=None,
        )

    assert terra_batch_received == [["req-2", "req-4", "req-6"]]
    assert result.validator_agent_run_count == 1
    assert result.batch_validator_run_count == 1
    for i in range(8):
        res = result.dedupe_group_results[i][0]
        assert res.request_id == f"req-{i}"
        if i in {2, 4, 6}:
            assert res.resolved_values["gene_id"] == f"WB:TERRA_req-{i}"
        else:
            assert res.resolved_values["gene_id"] == f"WB:WBGene0000000{i}"

    # All-accepted batch -> ZERO Terra calls!
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    with active_prefetch_store(store):
        all_ok = _execute_validator_run_group_uncaptured(
            run_group,
            grouped_jobs=grouped_jobs,
            agent_runner=_fail_single_runner,
            batch_runner=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Terra must not be called")),
            event_emitter=None,
        )
    assert all_ok.validator_agent_run_count == 0
    assert all_ok.batch_validator_run_count == 0
    assert len(all_ok.dedupe_group_results) == 8


def test_shadow_mode_keeps_terra_authoritative_and_records_agreement(monkeypatch):
    events = _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "shadow")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))

    store = PrefetchStore()
    job = _make_gene_job("shadow-1", "daf-16")
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={"method": "search_genes", "gene_symbol": "daf-16", "include_synonyms": True, "limit": 20, "data_provider": "WB"},
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
                "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
            },
            duration_ms=1.0,
            ok=True,
        )
    )

    terra_called = []

    def _single_runner(req, *, binding):
        del binding
        terra_called.append(req.request_id)
        # Return a different curie so shadow disagreement is also exercised.
        return _terra_gene_result(req, "WB:TERRA_SHADOW")

    with active_prefetch_store(store):
        res = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job]],
            agent_runner=_single_runner,
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert terra_called == ["shadow-1"]
    assert res.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:TERRA_SHADOW"
    fp_events = [e for e in events if e["event_type"] == FAST_PATH_EVENT_TYPE]
    assert len(fp_events) == 1
    assert fp_events[0]["output_summary"]["decision"] == "shadow_would_accept"
    assert fp_events[0]["output_summary"]["validator_agent_status"] == "resolved"
    assert fp_events[0]["output_summary"]["shadow_agreed_with_validator_agent"] is False


def test_dedupe_safety_splits_for_gemini_and_recollapses_for_validator_agent(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")

    store = PrefetchStore()
    job_a = _make_gene_job("dup-a", "daf-16", extra_inputs={"evidence_quote": "Quote A"})
    job_b = _make_gene_job("dup-b", "daf-16", extra_inputs={"evidence_quote": "Quote B"})
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={"method": "search_genes", "gene_symbol": "daf-16", "include_synonyms": True, "limit": 20, "data_provider": "WB"},
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
                "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
            },
            duration_ms=1.0,
            ok=True,
        )
    )

    # 1. Enforce mode, both accepted -> 2 items * 2 orders = 4 Gemini calls, 0 Terra calls.
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    with active_prefetch_store(store):
        res = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job_a, job_b]],
            agent_runner=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Terra not expected")),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert len(transport.calls) == 4
    assert [r.request_id for r in res.dedupe_group_results[0]] == ["dup-a", "dup-b"]

    # 2. Enforce mode, both escalated -> 4 Gemini calls, RE-COLLAPSED to ONLY 1 Terra call!
    esc_transport = _patch_transport(
        monkeypatch,
        _FakeDecisionsTransport(_clear_winner_responder(winner_match=0.50)),
    )
    terra_calls: list[str] = []
    with active_prefetch_store(store):
        res_esc = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job_a, job_b]],
            agent_runner=lambda req, *, binding: (
                terra_calls.append(req.request_id) or _terra_gene_result(req, "WB:TERRA_COLLAPSED")
            ),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert len(esc_transport.calls) == 4
    assert terra_calls == ["dup-a"]
    assert res_esc.validator_agent_run_count == 1
    assert [r.request_id for r in res_esc.dedupe_group_results[0]] == ["dup-a", "dup-b"]

    # 3. Shadow mode -> 4 Gemini calls, STILL ONLY 1 Terra call (never multiplies Terra runs!).
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "shadow")
    shadow_transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    shadow_terra_calls: list[str] = []
    with active_prefetch_store(store):
        res_shadow = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job_a, job_b]],
            agent_runner=lambda req, *, binding: (
                shadow_terra_calls.append(req.request_id) or _terra_gene_result(req, "WB:WBGene00000912")
            ),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert len(shadow_transport.calls) == 4
    assert shadow_terra_calls == ["dup-a"]
    assert res_shadow.validator_agent_run_count == 1
    assert [r.request_id for r in res_shadow.dedupe_group_results[0]] == ["dup-a", "dup-b"]


def test_bypasses_reconsideration_custom_validator_curator_revalidation_and_off(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    store = PrefetchStore()
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={"method": "search_genes", "gene_symbol": "daf-16", "include_synonyms": True, "limit": 20, "data_provider": "WB"},
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
                "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
            },
            duration_ms=1.0,
            ok=True,
        )
    )

    from src.lib.validation_review.validator_adapter import RECONSIDERATION_INPUT

    # 1. Reconsideration active
    job = _make_gene_job("byp-1", "daf-16")
    tok = RECONSIDERATION_INPUT.set({"context": {}})
    try:
        with active_prefetch_store(store):
            _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[job]],
                agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA"),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
            )
    finally:
        RECONSIDERATION_INPUT.reset(tok)
    assert len(transport.calls) == 0

    # 2. Custom validator pin
    custom_job = _make_gene_job("byp-2", "daf-16", binding_raw={"custom_validator": {"agent_id": "custom"}})
    with active_prefetch_store(store):
        _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[custom_job]],
            agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA"),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert len(transport.calls) == 0

    # 3. Curator revalidation
    with active_prefetch_store(store):
        _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job]],
            agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA"),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
            runtime_context=ValidatorRuntimeContext(curator_revalidation=[{"intent": "retry"}]),
        )
    assert len(transport.calls) == 0

    # 4. Mode off
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "off")
    with active_prefetch_store(store):
        _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job]],
            agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA"),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert len(transport.calls) == 0


def test_provider_error_fails_open_while_budget_and_history_errors_propagate(monkeypatch):
    _capture_trace_events(monkeypatch)
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="err-1",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["err-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )

    # 1. Ordinary provider error -> fails open (escalated) and reports once.
    reported = []
    import src.lib.domain_packs.validation_fast_path as fp_mod

    monkeypatch.setattr(fp_mod, "_report_unexpected_fast_path_failure", lambda et, **kw: reported.append((et, kw)))

    def _boom(_in, _q):
        raise QuickCheckProviderError("gemini", status_code=503, code="UNAVAILABLE")

    _patch_transport(monkeypatch, _FakeDecisionsTransport(_boom))
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"err-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"err-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["err-1"]
    assert out.decision == "escalated"
    assert "provider_error" in out.escalation_codes
    assert len(reported) == 1

    # 2. HistoryRecordingError propagates!
    from src.lib.validation_history.store import HistoryRecordingError
    import src.lib.validation_history.runtime as hist_rt

    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    monkeypatch.setattr(
        hist_rt,
        "record_fast_path_runner_receipt",
        lambda **_kw: (_ for _ in ()).throw(HistoryRecordingError("db down")),
    )
    with pytest.raises(HistoryRecordingError):
        screen_fast_path_requests(
            requests=[req],
            bindings_by_request_id={"err-1": SimpleNamespace(route_value=None)},
            compact_runtime=rt,
            seeded_ids={"err-1"},
            finalization_checker=_validator_result_finalization_feedback,
            mode="enforce",
        )


def test_trace_event_redaction_and_trace_review_analyzers(monkeypatch):
    events = _capture_trace_events(monkeypatch)
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    schema = get_agent_schema("GeneResultEnvelope")

    sensitive_quote = "SECRET_PAPER_QUOTE_98765_UNIQUE"
    sensitive_symbol = "SUPER_SECRET_GENE_XYZ"
    sensitive_curie = "WB:WBGene999888777"
    req = _make_request(
        request_id="req-redact-1",
        agent_id="gene_validation",
        selected_inputs={"mention": sensitive_symbol, "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
        evidence=[{"evidence_record_id": "ev-1", "verified_quote": sensitive_quote}],
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["req-redact-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": sensitive_symbol},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": sensitive_curie, "symbol": sensitive_symbol, "taxon": "NCBITaxon:6239"}],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"req-redact-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"req-redact-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["req-redact-1"]
    assert out.accepted is True
    assert len(events) == 1
    serialized_event = json.dumps(events[0])
    assert sensitive_quote not in serialized_event
    assert sensitive_symbol not in serialized_event
    assert sensitive_curie not in serialized_event
    payload = events[0]["output_summary"]
    assert payload["decision"] == "accepted"
    assert payload["winner_record_ref"].startswith("vr:")
    assert payload["usage"]["input"] == 800


def test_mixed_batch_single_remainder_uses_single_runner_and_records_receipt(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")

    receipts: list[dict[str, Any]] = []
    import src.lib.validation_history.runtime as hist_rt

    monkeypatch.setattr(
        hist_rt,
        "record_fast_path_runner_receipt",
        lambda **kwargs: receipts.append(deepcopy(kwargs)),
    )

    def _one_escalate(input_text: str, questions: list[dict[str, Any]]) -> DecisionsCallResult:
        env = json.loads(input_text)
        if env["request"]["selected_inputs"]["mention"] == "gene1":
            return _clear_winner_responder(winner_match=0.50)(input_text, questions)
        return _clear_winner_responder()(input_text, questions)

    _patch_transport(monkeypatch, _FakeDecisionsTransport(_one_escalate))
    store = PrefetchStore()
    grouped_jobs = []
    for i in range(3):
        sym = f"gene{i}"
        grouped_jobs.append([_make_gene_job(f"sreq-{i}", sym)])
        store.put(
            PrefetchRecord(
                tool_id="agr_curation_query",
                arguments={"method": "search_genes", "gene_symbol": sym, "include_synonyms": True, "limit": 20, "data_provider": "WB"},
                payload={
                    "status": "ok",
                    "lookup_status": "success",
                    "data": [{"curie": f"WB:WBGene0000010{i}", "symbol": sym, "taxon": "NCBITaxon:6239"}],
                    "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
                },
                duration_ms=1.0,
                ok=True,
            )
        )

    single_calls: list[str] = []

    def _single_runner(req, *, binding):
        del binding
        single_calls.append(req.request_id)
        return _terra_gene_result(req, "WB:TERRA_SINGLE")

    with active_prefetch_store(store):
        res = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0, 1, 2), batch_key="gene"),
            grouped_jobs=grouped_jobs,
            agent_runner=_single_runner,
            batch_runner=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Batch runner not expected for 1 remainder")),
            event_emitter=None,
        )
    assert single_calls == ["sreq-1"]
    assert res.validator_agent_run_count == 1
    assert res.batch_validator_run_count == 0
    assert res.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:WBGene00000100"
    assert res.dedupe_group_results[1][0].resolved_values["gene_id"] == "WB:TERRA_SINGLE"
    assert res.dedupe_group_results[2][0].resolved_values["gene_id"] == "WB:WBGene00000102"
    assert len(receipts) == 1
    assert receipts[0]["provider"] == "gemini"
    assert receipts[0]["model"] == "gemini-decision-2"
    assert receipts[0]["request_ids"] == ["sreq-0", "sreq-1", "sreq-2"]
    assert receipts[0]["usage"] == {"input": 2400, "cached_input": 600, "cache_write_input": 0, "output": 240}


@pytest.mark.parametrize("fields", [{}, {"output": "40"}, {"output": 40.5}, {"output": True}])
def test_fast_path_usage_requires_every_integer_field(fields):
    inputs = {"input": 400, "cached_input": 100, "cache_write_input": 0}
    assert _sum_usage([{**inputs, "output": 40}, {**inputs, **fields}]) is None


def test_fast_path_partial_usage_preserves_reported_calls_and_complete_rubrics(monkeypatch):
    events = _capture_trace_events(monkeypatch)
    respond = _clear_winner_responder()

    def _respond(input_text, questions):
        result = respond(input_text, questions)
        label = json.loads(input_text)["request"]["selected_inputs"]["label"]
        winner = next(q for q in questions if q["name"] == "winner")
        order = "reversed" if winner["choices"][0]["value"] == ESCALATE_WINNER_CHOICE else "forward"
        return replace(
            result,
            request_id=f"{label}-{order}",
            usage=None if label == "division" and order == "reversed" else result.usage,
        )

    _patch_transport(monkeypatch, _FakeDecisionsTransport(_respond))
    requests = [
        _make_request(
            request_id=label,
            agent_id="ontology_term_validation",
            selected_inputs={"label": label, "ontology_family": family},
            expected_result_fields={"term_curie": "curie"},
        )
        for label, family in [("division", "go"), ("growth", "go"), ("diabetes", "disease")]
    ]
    runtime = runtime_for_schema(requests, result_schema=get_agent_schema("OntologyTermValidationResult"))
    assert runtime is not None
    for req, curie in zip(requests, ["GO:0051301", "GO:0040007", "DOID:9351"], strict=True):
        runtime.seed_prefetched_lookup(
            [req.request_id],
            tool_name="agr_curation_query",
            arguments={"method": "search_ontology_terms", "term": req.request_id},
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [{"curie": curie, "name": req.request_id}],
                "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
            },
        )

    bindings = {req.request_id: SimpleNamespace(route_value=None) for req in requests}
    with (
        patch("src.lib.validation_history.runtime.record_fast_path_runner_receipt") as record_receipt,
        patch("src.lib.openai_agents.paper_run_budget.record_paper_run_quick_check_usage") as record_usage,
    ):
        outcomes = screen_fast_path_requests(
            requests=requests,
            bindings_by_request_id=bindings,
            compact_runtime=runtime,
            seeded_ids=set(bindings),
            finalization_checker=_validator_result_finalization_feedback,
            mode="enforce",
        )

    reported = {"input": 400, "cached_input": 100, "cache_write_input": 0, "output": 40}
    assert record_usage.call_count == 5
    budget_calls = [call.kwargs for call in record_usage.call_args_list]
    assert {call["request_id"]: call["usage_totals"] for call in budget_calls} == {
        "division-forward": reported,
        "growth-forward": reported,
        "growth-reversed": reported,
        "diabetes-forward": reported,
        "diabetes-reversed": reported,
    }
    complete = {"input": 800, "cached_input": 200, "cache_write_input": 0, "output": 80}
    expected = {"division": None, "growth": complete, "diabetes": complete}
    assert all(outcome.accepted for outcome in outcomes.values())
    assert {key: outcome.usage for key, outcome in outcomes.items()} == expected
    traces = [event["output_summary"] for event in events]
    assert {trace["request_id"]: trace["usage"] for trace in traces} == expected
    receipts = [call.kwargs for call in record_receipt.call_args_list]
    assert {tuple(receipt["request_ids"]): receipt["usage"] for receipt in receipts} == {
        ("division", "growth"): None,
        ("diabetes",): complete,
    }


def test_review_and_paper_run_budget_integration(monkeypatch):
    _capture_trace_events(monkeypatch)
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="bud-1",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["bud-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )

    # 1. Verify review provider registration + settlement + paper-run usage recording fire for every order.
    reg_calls = []
    settle_calls = []
    paper_usage_calls = []

    import src.lib.validation_review.provider as rev_prov
    import src.lib.openai_agents.paper_run_budget as prb

    async def _fake_register(*, operation, model, reviewer_turn=False):
        reg_calls.append((operation, model, reviewer_turn))
        return ("budget", f"rid-{len(reg_calls)}", {"initial_tokens": 0})

    monkeypatch.setattr(rev_prov, "register_provider_call", _fake_register)
    monkeypatch.setattr(rev_prov, "settle", lambda res, usage: settle_calls.append((res, usage)))
    monkeypatch.setattr(
        prb,
        "record_paper_run_quick_check_usage",
        lambda **kw: paper_usage_calls.append(kw),
    )

    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"bud-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"bud-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["bud-1"]
    assert out.accepted is True
    assert len(reg_calls) == 2
    assert all(op == "decisions" and model == "gemini-decision-2" for op, model, _ in reg_calls)
    assert len(settle_calls) == 2
    assert all(usage["status"] == "reported" and usage["input_tokens"] == 400 for _, usage in settle_calls)
    assert len(paper_usage_calls) == 2

    # 2. PaperRunBudgetExceededError propagates instead of failing open!
    from src.lib.openai_agents.paper_run_budget import PaperRunBudgetExceededError

    monkeypatch.setattr(
        prb,
        "admit_paper_run_budget",
        lambda: (_ for _ in ()).throw(
            PaperRunBudgetExceededError(limit_type="cost", limit=1.0, observed=2.0)
        ),
    )
    with pytest.raises(PaperRunBudgetExceededError):
        screen_fast_path_requests(
            requests=[req],
            bindings_by_request_id={"bud-1": SimpleNamespace(route_value=None)},
            compact_runtime=rt,
            seeded_ids={"bud-1"},
            finalization_checker=_validator_result_finalization_feedback,
            mode="enforce",
        )



# ---------------------------------------------------------------------------
# 5. Tri-model review regression tests (Items #1-#9)
# ---------------------------------------------------------------------------


def test_dual_order_k3_reverses_candidates_choices_and_questions_without_double_reversal(monkeypatch):
    _capture_trace_events(monkeypatch)
    transport = _patch_transport(
        monkeypatch,
        _FakeDecisionsTransport(_clear_winner_responder(winner_label="R2")),
    )
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="k3-order",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rows = [
        {"curie": f"WB:WBGene0000000{i}", "symbol": f"daf-{15 + i}", "taxon": "NCBITaxon:6239"}
        for i in range(1, 4)
    ]
    rt.seed_prefetched_lookup(
        ["k3-order"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16", "data_provider": "WB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": rows,
            "coverage": {"complete": True, "result_capped": False, "returned_count": 3},
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"k3-order": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"k3-order"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["k3-order"]
    assert out.accepted is True
    assert len(transport.calls) == 2

    fwd_call, rev_call = transport.calls
    fwd_env = json.loads(fwd_call["input_text"])
    rev_env = json.loads(rev_call["input_text"])

    # Candidates reverse strictly once: [R1, R2, R3] -> [R3, R2, R1]
    assert [c["candidate_id"] for c in fwd_env["candidates"]] == ["R1", "R2", "R3"]
    assert [c["candidate_id"] for c in rev_env["candidates"]] == ["R3", "R2", "R1"]

    # Winner choices reverse strictly once: [R1, R2, R3, ESC] -> [ESC, R3, R2, R1]
    fwd_winner = next(q for q in fwd_call["questions"] if q["name"] == "winner")
    rev_winner = next(q for q in rev_call["questions"] if q["name"] == "winner")
    assert [c["value"] for c in fwd_winner["choices"]] == ["R1", "R2", "R3", ESCALATE_WINNER_CHOICE]
    assert [c["value"] for c in rev_winner["choices"]] == [ESCALATE_WINNER_CHOICE, "R3", "R2", "R1"]

    # Reason and assess__* choices reverse strictly once
    fwd_reason = next(q for q in fwd_call["questions"] if q["name"] == "reason")
    rev_reason = next(q for q in rev_call["questions"] if q["name"] == "reason")
    assert [c["value"] for c in rev_reason["choices"]] == list(
        reversed([c["value"] for c in fwd_reason["choices"]])
    )

    fwd_assess_r1 = next(q for q in fwd_call["questions"] if q["name"] == "assess__R1")
    rev_assess_r1 = next(q for q in rev_call["questions"] if q["name"] == "assess__R1")
    assert [c["value"] for c in rev_assess_r1["choices"]] == list(
        reversed([c["value"] for c in fwd_assess_r1["choices"]])
    )

    # Per-candidate match__, conflict__, and assess__ questions follow R3, R2, R1 in reversed call
    fwd_match_names = [q["name"] for q in fwd_call["questions"] if q["name"].startswith("match__")]
    rev_match_names = [q["name"] for q in rev_call["questions"] if q["name"].startswith("match__")]
    assert fwd_match_names == ["match__R1", "match__R2", "match__R3"]
    assert rev_match_names == ["match__R3", "match__R2", "match__R1"]

    fwd_assess_names = [q["name"] for q in fwd_call["questions"] if q["name"].startswith("assess__")]
    rev_assess_names = [q["name"] for q in rev_call["questions"] if q["name"].startswith("assess__")]
    assert fwd_assess_names == ["assess__R1", "assess__R2", "assess__R3"]
    assert rev_assess_names == ["assess__R3", "assess__R2", "assess__R1"]

    # Transport entered ONCE across both orders (shared client lifecycle).
    assert transport.enter_count == 1
    assert transport.exit_count == 1


@pytest.mark.parametrize("bad_winner_assess", ["excluded_different_identity", ASSESS_PLAUSIBLE_CHOICE])
def test_winner_assessment_mismatch_escalates(monkeypatch, bad_winner_assess):
    _capture_trace_events(monkeypatch)
    _patch_transport(
        monkeypatch,
        _FakeDecisionsTransport(
            _clear_winner_responder(
                winner_label="R1",
                assess_override={"R1": bad_winner_assess},
            )
        ),
    )
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="win-assess",
        agent_id="gene_validation",
        selected_inputs={"mention": "Shh", "data_provider": "MGI"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["win-assess"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "Shh", "data_provider": "MGI"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {"curie": "MGI:98297", "symbol": "Shh", "taxon": "NCBITaxon:10090"},
                {"curie": "MGI:99999", "symbol": "Shh2", "taxon": "NCBITaxon:10090"},
            ],
            "coverage": {"complete": True, "result_capped": False, "returned_count": 2},
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"win-assess": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"win-assess"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["win-assess"]
    assert out.accepted is False
    assert out.decision == "escalated"
    assert "winner_assessment_mismatch" in out.escalation_codes


def test_remaining_validator_agent_batches_respect_batch_max_size(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(winner_match=0.50)))

    store = PrefetchStore()
    grouped_jobs = []
    for i in range(5):
        sym = f"gene{i}"
        job = _make_gene_job(f"cap-req-{i}", sym)
        job.match.binding.batch_max_size = 2
        grouped_jobs.append([job])
        store.put(
            PrefetchRecord(
                tool_id="agr_curation_query",
                arguments={"method": "search_genes", "gene_symbol": sym, "include_synonyms": True, "limit": 20, "data_provider": "WB"},
                payload={
                    "status": "ok",
                    "lookup_status": "success",
                    "data": [{"curie": f"WB:WBGene0000020{i}", "symbol": sym, "taxon": "NCBITaxon:6239"}],
                    "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
                },
                duration_ms=1.0,
                ok=True,
            )
        )

    batch_sizes: list[int] = []
    single_ids: list[str] = []

    def _batch_runner(jobs, *, binding):
        del binding
        batch_sizes.append(len(jobs))
        return [_terra_gene_result(j.request, f"WB:BATCH_{j.request.request_id}") for j in jobs]

    def _single_runner(req, *, binding):
        del binding
        single_ids.append(req.request_id)
        return _terra_gene_result(req, f"WB:SINGLE_{req.request_id}")

    with active_prefetch_store(store):
        res = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=tuple(range(5)), batch_key="gene"),
            grouped_jobs=grouped_jobs,
            agent_runner=_single_runner,
            batch_runner=_batch_runner,
            event_emitter=None,
        )
    # 5 escalated jobs with batch_max_size=2 -> chunks of [2, 2] + 1 single run!
    assert batch_sizes == [2, 2]
    assert single_ids == ["cap-req-4"]
    assert res.batch_validator_run_count == 2
    assert res.validator_agent_run_count == 3


def test_fast_path_authorization_reports_database_outage_once(caplog):
    from sqlalchemy.exc import OperationalError
    from src.lib.agent_studio.catalog_service import resolve_system_validator_fast_path_authorization

    outage = OperationalError(
        "SELECT * FROM private_agents",
        {"user_id": 987654},
        RuntimeError("password=fake-db-secret"),
    )
    with (
        patch("src.lib.agent_studio.agent_service.get_agent_by_key", side_effect=outage),
        patch("src.lib.observability.runtime.report_runtime_exception") as report,
    ):
        result = resolve_system_validator_fast_path_authorization(
            "private-agent", authenticated_groups=("private-group",), user_id=987654,
        )

    assert result == (False, frozenset(), "agent_runtime_unavailable")
    report.assert_called_once()
    (error,) = report.call_args.args
    assert isinstance(error, RuntimeError)
    assert error.__traceback__ is not None
    assert error.__cause__ is error.__context__ is None
    assert report.call_args.kwargs == {
        "component": "validation_fast_path",
        "operation": "validator_fast_path_authorization_failed",
        "level": "warning",
        "include_request": False,
    }
    for sensitive in (
        "SELECT", "private_agents", "987654", "fake-db-secret", "private-agent", "private-group",
    ):
        assert sensitive not in str(error) + caplog.text


def test_fast_path_authorization_reporter_failure_preserves_ordinary_routing(monkeypatch, caplog):
    from sqlalchemy.exc import TimeoutError as DatabaseTimeoutError
    import src.lib.agent_studio.catalog_service as cat_mod

    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    with (
        patch(
            "src.lib.agent_studio.agent_service.get_agent_by_key",
            side_effect=DatabaseTimeoutError("private-db"),
        ),
        patch(
            "src.lib.observability.runtime.report_runtime_exception",
            side_effect=RuntimeError("private-report"),
        ) as report,
    ):
        result = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[_make_gene_job("auth-outage", "daf-16")]],
            agent_runner=lambda request, *, binding: _terra_gene_result(request, "WB:ORDINARY"),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )

    report.assert_called_once()
    assert not transport.calls
    assert result.validator_agent_run_count == 1
    assert result.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:ORDINARY"
    (warning,) = [record for record in caplog.records if record.name == cat_mod.__name__]
    assert warning.levelname == "WARNING"
    assert warning.sentry_skip_event is True
    assert warning.exc_info is None
    assert "private-db" not in caplog.text
    assert "private-report" not in caplog.text


@pytest.fixture
def expect_no_runtime_reports():
    with patch("src.lib.observability.runtime.report_runtime_exception") as report:
        yield
        report.assert_not_called()


@pytest.mark.usefixtures("expect_no_runtime_reports")
def test_runtime_authorization_prompt_override_and_empty_tools_bypass_fast_path(monkeypatch):
    _capture_trace_events(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "true")
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))

    import src.lib.agent_studio.catalog_service as cat_mod
    import src.lib.domain_packs.validation_prefetch as vp_mod

    prefetch_called = []
    monkeypatch.setattr(
        vp_mod,
        "execute_prefetch_for_requests",
        lambda *a, **kw: prefetch_called.append(True),
    )

    job = _make_gene_job("auth-1", "daf-16")

    # 1. Unauthorized/inactive DB agent -> bypasses fast-path AND does not run on-demand prefetch.
    monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda *_a, **_kw: None)
    res_unauth = _execute_validator_run_group_uncaptured(
        _ValidatorRunGroup(dedupe_group_indexes=(0,)),
        grouped_jobs=[[job]],
        agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA_UNAUTH"),
        batch_runner=lambda *_a, **_kw: [],
        event_emitter=None,
    )
    assert res_unauth.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:TERRA_UNAUTH"
    assert len(transport.calls) == 0
    assert len(prefetch_called) == 0

    # 2. Active prompt override in context -> resolve_system_validator_fast_path_authorization rejects!
    from src.lib.prompts.context import PromptOverride, clear_prompt_override, set_prompt_override

    monkeypatch.undo()
    _capture_trace_events(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "true")
    transport2 = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    monkeypatch.setattr(
        vp_mod,
        "execute_prefetch_for_requests",
        lambda *a, **kw: prefetch_called.append(True),
    )
    set_prompt_override(
        PromptOverride(
            agent_name="gene_validation",
            content="Custom prompt",
            custom_agent_id="ca_test_override",
        )
    )
    try:
        authorized, _tools, deny_reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "gene_validation",
            authenticated_groups=("WB",),
        )
        assert authorized is False
        assert deny_reason == "active_prompt_override"
        res_ov = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job]],
            agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA_OV"),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
        assert res_ov.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:TERRA_OV"
        assert len(transport2.calls) == 0
        assert len(prefetch_called) == 0
    finally:
        clear_prompt_override()

    # 3. Authorized agent with EMPTY tool_ids -> preserves empty allowed_tools (no seed, no prefetch, no Gemini).
    _allow_all_tool_policies(monkeypatch, authorized_tools=frozenset())
    store = PrefetchStore()
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={"method": "search_genes", "gene_symbol": "daf-16", "include_synonyms": True, "limit": 20, "data_provider": "WB"},
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
                "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
            },
            duration_ms=1.0,
            ok=True,
        )
    )
    with active_prefetch_store(store):
        res_empty = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job]],
            agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA_EMPTY_TOOLS"),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )
    assert res_empty.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:TERRA_EMPTY_TOOLS"
    assert len(transport2.calls) == 0
    assert len(prefetch_called) == 0


def test_review_budget_pinning_per_attempt_retries_settlement_propagation_and_receipt_integrity(monkeypatch):
    _capture_trace_events(monkeypatch)
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="ret-1",
        binding_id="gene.symbol",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["ret-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )

    import src.lib.validation_review.provider as rev_prov
    import src.lib.validation_review.validator_adapter as adapter_mod
    import src.lib.validation_history.runtime as hist_rt
    from src.lib.validation_review.decisions_transport import (
        QuickCheckResponseError,
        QuickCheckUnavailable,
    )

    # 1. Multi-rubric pinning on one binding uses distinct operation keys!
    from contextlib import nullcontext
    from src.lib.validation_review.admission import ReviewStopped

    pinned_facts: dict[str, dict[str, Any]] = {}

    class _FakeDb:
        def scalar(self, stmt):
            # Look up the operation_id filter value from SQLAlchemy binary criteria.
            for crit in getattr(stmt, "_where_criteria", ()):
                right = getattr(crit, "right", None)
                val = getattr(right, "value", None)
                if isinstance(val, str) and val in pinned_facts:
                    return SimpleNamespace(body=pinned_facts[val])
            return None

    class _FakeSessionLocal:
        @staticmethod
        def begin():
            return nullcontext(_FakeDb())

    fake_store = SimpleNamespace(
        SessionLocal=_FakeSessionLocal,
        HistoryAccessError=RuntimeError,
        _artifact=lambda _db, _aid, _scope: None,
        _fact=lambda _db, _aid, fid, kind=None: {"id": fid, "kind": kind},
        _content=lambda _db, fact: (
            fact.body
            if hasattr(fact, "body")
            else {"input": {"binding_id": "subject.router", "route_value": None}}
        ),
        canonical=lambda payload: (json.dumps(payload, sort_keys=True), b""),
    )

    with monkeypatch.context() as pin_mp:
        pin_mp.setattr(adapter_mod, "store", fake_store)
        pin_mp.setattr(
            adapter_mod,
            "append_fact",
            lambda _db, _aid, *, operation_id, kind, body: pinned_facts.__setitem__(
                operation_id, deepcopy(body)
            ),
        )
        tok_b = rev_prov.ACTIVE_BUDGET.set(SimpleNamespace(episode_id="ep-1"))
        tok_e = hist_rt.ACTIVE_VALIDATION_EXECUTION.set(
            (
                SimpleNamespace(artifact_id="art-1", scope="scope-1"),
                {"execution_id": "exec-1", "attempt_ids": ["att-1"]},
            )
        )
        try:
            adapter_mod.pin_fast_path_validator(
                binding_id="subject.router",
                provider="gemini",
                model="gemini-decision-2",
                rubric_id="alliance.gene",
                rubric_version="v1",
                rubric_fingerprint="fp-gene",
                thresholds={"max_candidates": 5},
            )
            adapter_mod.pin_fast_path_validator(
                binding_id="subject.router",
                provider="gemini",
                model="gemini-decision-2",
                rubric_id="alliance.allele",
                rubric_version="v1",
                rubric_fingerprint="fp-allele",
                thresholds={"max_candidates": 5},
            )
            # Re-pinning same rubric with changed fingerprint raises ReviewStopped!
            with pytest.raises(ReviewStopped, match="configured_validator_changed"):
                adapter_mod.pin_fast_path_validator(
                    binding_id="subject.router",
                    provider="gemini",
                    model="gemini-decision-2",
                    rubric_id="alliance.gene",
                    rubric_version="v1",
                    rubric_fingerprint="fp-gene-CHANGED",
                    thresholds={"max_candidates": 5},
                )
        finally:
            hist_rt.ACTIVE_VALIDATION_EXECUTION.reset(tok_e)
            rev_prov.ACTIVE_BUDGET.reset(tok_b)
    pinned_ops = list(pinned_facts.keys())
    assert len(pinned_ops) == 2
    assert pinned_ops[0] != pinned_ops[1]
    assert pinned_ops[0].endswith(":rubric:alliance.gene")
    assert pinned_ops[1].endswith(":rubric:alliance.allele")

    # 2. Retry loop registers + settles EVERY HTTP attempt (1 transient 503 + 1 success on forward + 1 success on reversed = 3 registrations/settlements).
    monkeypatch.setenv("VALIDATION_FAST_PATH_MAX_RETRIES", "1")
    attempt_counter = {"n": 0}
    clear = _clear_winner_responder()

    def _flaky_once(input_text: str, questions: list[dict[str, Any]]) -> DecisionsCallResult:
        attempt_counter["n"] += 1
        if attempt_counter["n"] == 1:
            raise QuickCheckProviderError("gemini", status_code=503, code="UNAVAILABLE")
        return clear(input_text, questions)

    reg_calls: list[str] = []
    settle_calls: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []

    async def _fake_reg(*, operation, model, reviewer_turn=False):
        del operation, model, reviewer_turn
        reg_calls.append(f"r-{len(reg_calls) + 1}")
        return ("budget", reg_calls[-1], {"initial_tokens": 0})

    monkeypatch.setattr(rev_prov, "register_provider_call", _fake_reg)
    monkeypatch.setattr(
        rev_prov,
        "settle",
        lambda _res, usage: settle_calls.append(dict(usage) if usage is not None else None),
    )
    monkeypatch.setattr(hist_rt, "record_fast_path_runner_receipt", lambda **kw: receipts.append(deepcopy(kw)))
    monkeypatch.setattr("src.lib.domain_packs.validation_fast_path._retry_delay_seconds", lambda *a, **kw: 0.0)

    flaky_transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_flaky_once))
    out_retry = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"ret-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"ret-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ret-1"]
    assert out_retry.accepted is True
    assert len(reg_calls) == 3
    assert len(settle_calls) == 3
    assert [s["status"] if s is not None else None for s in settle_calls] == [
        None,
        "reported",
        "reported",
    ]
    assert flaky_transport.enter_count == 1
    assert len(receipts) == 1
    assert receipts[0]["outcomes"][0]["rubric_id"] == "alliance.gene"
    assert receipts[0]["outcomes"][0]["rubric_fingerprint"]

    # 3. Malformed QuickCheckResponseError preserves reported usage & request_id on receipt!
    receipts.clear()

    def _malformed(_in, _q):
        err = QuickCheckResponseError("bad schema")
        err.request_id = "goog-malformed-99"
        err.usage = {"input": 321, "cached_input": 0, "cache_write_input": 0, "output": 12}
        raise err

    _patch_transport(monkeypatch, _FakeDecisionsTransport(_malformed))
    out_mal = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"ret-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"ret-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ret-1"]
    assert out_mal.decision == "escalated"
    assert "malformed_provider_response" in out_mal.escalation_codes
    assert "goog-malformed-99" in out_mal.provider_request_ids
    assert out_mal.usage is not None and out_mal.usage["input"] == 642
    assert len(receipts) == 1
    assert "goog-malformed-99" in receipts[0]["provider_request_ids"]

    # 4. QuickCheckUnavailable before any provider attempt -> NO runner_receipt written!
    receipts.clear()
    import src.lib.domain_packs.validation_fast_path as fp_mod

    monkeypatch.setattr(
        fp_mod,
        "_build_fast_path_transport",
        lambda **_kw: (_ for _ in ()).throw(QuickCheckUnavailable("no key")),
    )
    out_unavail = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"ret-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"ret-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ret-1"]
    assert out_unavail.decision == "escalated"
    assert "provider_unavailable" in out_unavail.escalation_codes
    assert len(receipts) == 0

    # 5. Settlement DB error propagates (never swallowed into fail-open)!
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    monkeypatch.setattr(
        rev_prov,
        "settle",
        lambda _res, _u: (_ for _ in ()).throw(RuntimeError("settlement db write failed")),
    )
    with pytest.raises(RuntimeError, match="settlement db write failed"):
        screen_fast_path_requests(
            requests=[req],
            bindings_by_request_id={"ret-1": SimpleNamespace(route_value=None)},
            compact_runtime=rt,
            seeded_ids={"ret-1"},
            finalization_checker=_validator_result_finalization_feedback,
            mode="enforce",
        )


def test_provider_disabled_and_composite_rubric_skip_credentials_cleanly(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("LLM_DISABLED_PROVIDERS", "gemini")

    from src.lib.domain_packs.validation_fast_path import has_fast_path_credentials

    assert has_fast_path_credentials() is False

    # Dispatch bypasses cleanly without crashing when Gemini is disabled by deployment policy!
    job = _make_gene_job("dis-1", "daf-16")
    res = _execute_validator_run_group_uncaptured(
        _ValidatorRunGroup(dedupe_group_indexes=(0,)),
        grouped_jobs=[[job]],
        agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:TERRA_DISABLED"),
        batch_runner=lambda *_a, **_kw: [],
        event_emitter=None,
    )
    assert res.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:TERRA_DISABLED"

    # Composite validator checks rubric BEFORE probing has_fast_path_credentials!
    monkeypatch.delenv("LLM_DISABLED_PROVIDERS", raising=False)
    cred_probes: list[bool] = []
    import src.lib.domain_packs.validation_fast_path as fp_mod

    monkeypatch.setattr(
        fp_mod,
        "has_fast_path_credentials",
        lambda: cred_probes.append(True) or True,
    )
    comp_req = _make_request(
        request_id="comp-skip",
        binding_id="cond.main",
        agent_id="experimental_condition_validation",
    )
    comp_binding = SimpleNamespace(
        binding_id="cond.main",
        route_value=None,
        raw={},
        batch_enabled=False,
        batch_max_size=None,
        batch_family=None,
        validator_agent=SimpleNamespace(
            package_id="agr.alliance",
            agent_id="experimental_condition_validation",
            to_dict=lambda: comp_req.validator_agent.model_dump(mode="json"),
        ),
        preflight_policy=None,
    )
    comp_job = ValidatorDispatchJob(
        match=SimpleNamespace(binding=comp_binding),
        request=comp_req,
        dispatch_context={},
    )
    comp_schema = get_agent_schema("ExperimentalConditionValidationResult")
    comp_res = comp_schema.model_validate(
        {
            "status": "resolved",
            "request_id": comp_req.request_id,
            "validator_binding_id": comp_req.validator_binding_id,
            "validator_agent": comp_req.validator_agent.model_dump(mode="json"),
            "target": comp_req.target.model_dump(mode="json"),
            "resolved_values": {},
            "resolved_objects": [],
            "missing_expected_fields": [],
            "candidates": [],
            "lookup_attempts": [],
            "explanation": "Terra composite.",
            "curator_message": "Terra composite.",
        },
        context={"domain_validation_request": comp_req},
    )
    _execute_validator_run_group_uncaptured(
        _ValidatorRunGroup(dedupe_group_indexes=(0,)),
        grouped_jobs=[[comp_job]],
        agent_runner=lambda _req, *, binding: comp_res,
        batch_runner=lambda *_a, **_kw: [],
        event_emitter=None,
    )
    assert cred_probes == []


def test_startup_config_validation_and_sanitized_sentry_reporting(monkeypatch):
    from src.lib.openai_agents.config import validate_validation_fast_path_settings

    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "bogus")
    with pytest.raises(RuntimeError, match="VALIDATION_FAST_PATH_MODE"):
        validate_validation_fast_path_settings()

    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_MAX_RISK", "2.0")
    with pytest.raises(RuntimeError, match="VALIDATION_FAST_PATH_MAX_RISK"):
        validate_validation_fast_path_settings()

    monkeypatch.delenv("VALIDATION_FAST_PATH_MAX_RISK", raising=False)
    validate_validation_fast_path_settings()

    # Verify unexpected assembly error & on-demand prefetch error report via sanitized Sentry facade
    # WITHOUT leaking any sensitive strings!
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    sentry_calls: list[dict[str, Any]] = []
    import src.lib.observability.runtime as obs_runtime

    monkeypatch.setattr(
        obs_runtime,
        "report_runtime_exception",
        lambda exc, **kw: sentry_calls.append({"exc": str(exc), **kw}),
    )

    secret_token = "SUPER_SECRET_BIOLOGICAL_ENTITY_4242"
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="sen-1",
        agent_id="gene_validation",
        selected_inputs={"mention": secret_token, "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["sen-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": secret_token},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "WB:WBGene00000912", "symbol": secret_token, "taxon": "NCBITaxon:6239"}],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    monkeypatch.setattr(
        rt,
        "assemble",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError(f"boom on {secret_token}")),
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"sen-1": SimpleNamespace(route_value=None)},
        compact_runtime=rt,
        seeded_ids={"sen-1"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["sen-1"]
    assert out.decision == "escalated"
    assert "assembly_rejected" in out.escalation_codes
    assert len(sentry_calls) == 1
    assert sentry_calls[0]["operation"] == "decisions_fast_path_assembly_failed"
    assert secret_token not in json.dumps(sentry_calls[0])

    # On-demand prefetch unexpected failure reports via sanitized Sentry facade without leaking secrets!
    sentry_calls.clear()
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "true")
    import src.lib.domain_packs.validation_prefetch as vp_mod

    monkeypatch.setattr(
        vp_mod,
        "execute_prefetch_for_requests",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(f"prefetch exploded for {secret_token}")),
    )
    job = _make_gene_job("sen-pf", secret_token)
    res_pf = _execute_validator_run_group_uncaptured(
        _ValidatorRunGroup(dedupe_group_indexes=(0,)),
        grouped_jobs=[[job]],
        agent_runner=lambda r, *, binding: _terra_gene_result(r, "WB:TERRA_PF"),
        batch_runner=lambda *_a, **_kw: [],
        event_emitter=None,
    )
    assert res_pf.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:TERRA_PF"
    assert len(sentry_calls) == 1
    assert sentry_calls[0]["operation"] == "decisions_fast_path_on_demand_prefetch_failed"
    assert secret_token not in json.dumps(sentry_calls[0])


# ---------------------------------------------------------------------------
# 6. Follow-up surgical review regression tests (Items #2–#6)
# ---------------------------------------------------------------------------


def test_uninitialized_prompt_cache_fails_closed_and_group_tool_policy_parity(monkeypatch):
    import src.lib.agent_studio.catalog_service as cat_mod
    from src.lib.prompts import cache as prompt_cache

    fake_agent = SimpleNamespace(
        agent_key="gene_validation",
        visibility="system",
        group_prompt_overrides={},
        group_rules_enabled=False,
        tool_ids=["agr_curation_query"],
        group_tool_policy={
            "rules": [
                {
                    "tool_id": "agr_curation_query",
                    "allowed_group_ids": ["MGI"],
                    "field_paths": ["gene"],
                }
            ]
        },
    )
    monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda _k, _kw: fake_agent)

    # 1. Uninitialized prompt cache MUST fail closed!
    monkeypatch.setattr(prompt_cache, "is_initialized", lambda: False)
    authorized, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
        "gene_validation",
        authenticated_groups=("MGI",),
    )
    assert authorized is False
    assert tools == frozenset()
    assert reason == "prompt_cache_unavailable"

    # 2. Initialized prompt cache with canonical package source_file + content applies resolve_group_tool_policy!
    from pathlib import Path
    import yaml

    repo_root = Path(__file__).resolve().parents[5]
    canonical_gene_prompt_content = yaml.safe_load(
        (repo_root / "packages" / "alliance" / "agents" / "gene" / "prompt.yaml").read_text(
            encoding="utf-8"
        )
    )["content"]
    monkeypatch.setattr(prompt_cache, "is_initialized", lambda: True)
    monkeypatch.setattr(
        prompt_cache,
        "get_prompt_optional",
        lambda *_a, **_kw: SimpleNamespace(
            source_file="packages/agr.alliance/agents/gene/prompt.yaml",
            content=canonical_gene_prompt_content,
        ),
    )

    # Group WB is denied agr_curation_query -> empty authorized_tools!
    auth_wb, tools_wb, reason_wb = cat_mod.resolve_system_validator_fast_path_authorization(
        "gene_validation",
        authenticated_groups=("WB",),
    )
    assert auth_wb is True
    assert reason_wb is None
    assert tools_wb == frozenset()

    # Group MGI is allowed agr_curation_query!
    auth_mgi, tools_mgi, reason_mgi = cat_mod.resolve_system_validator_fast_path_authorization(
        "gene_validation",
        authenticated_groups=("MGI",),
    )
    assert auth_mgi is True
    assert reason_mgi is None
    assert tools_mgi == frozenset({"agr_curation_query"})


def test_fatal_settlement_failure_reports_sanitized_exception_and_reraises_fatal(monkeypatch):
    _capture_trace_events(monkeypatch)
    schema = get_agent_schema("GeneResultEnvelope")
    req = _make_request(
        request_id="fat-settle-1",
        agent_id="gene_validation",
        selected_inputs={"mention": "daf-16", "data_provider": "WB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt = runtime_for_schema([req], result_schema=schema)
    rt.seed_prefetched_lookup(
        ["fat-settle-1"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "daf-16"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "WB:WBGene00000912", "symbol": "daf-16", "taxon": "NCBITaxon:6239"}],
            "coverage": {"returned_count": 1, "result_capped": False, "complete": True},
        },
    )

    import src.lib.observability.runtime as obs_runtime
    import src.lib.validation_review.provider as rev_prov
    from src.lib.validation_review.admission import ReviewStopped

    sentry_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        obs_runtime,
        "report_runtime_exception",
        lambda exc, **kw: sentry_calls.append({"exc": str(exc), **kw}),
    )

    async def _fake_reg(*, operation, model, reviewer_turn=False):
        del operation, model, reviewer_turn
        return ("budget", "rid-fatal", {"initial_tokens": 0})

    monkeypatch.setattr(rev_prov, "register_provider_call", _fake_reg)
    monkeypatch.setattr(
        rev_prov,
        "settle",
        lambda _res, _u: (_ for _ in ()).throw(RuntimeError("db down during fatal unwind")),
    )
    _patch_transport(
        monkeypatch,
        _FakeDecisionsTransport(
            lambda _i, _q: (_ for _ in ()).throw(ReviewStopped("budget_exhausted"))
        ),
    )

    with pytest.raises(ReviewStopped, match="budget_exhausted"):
        screen_fast_path_requests(
            requests=[req],
            bindings_by_request_id={"fat-settle-1": SimpleNamespace(route_value=None)},
            compact_runtime=rt,
            seeded_ids={"fat-settle-1"},
            finalization_checker=_validator_result_finalization_feedback,
            mode="enforce",
        )
    assert any(
        call["operation"] == "decisions_fast_path_fatal_settlement_failed"
        for call in sentry_calls
    )


def test_mixed_rubric_batch_emits_one_runner_receipt_per_distinct_rubric(monkeypatch):
    events = _capture_trace_events(monkeypatch)
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))
    ont_schema = get_agent_schema("OntologyTermValidationResult")

    req_go = _make_request(
        request_id="ont-go",
        binding_id="ont.shared",
        agent_id="ontology_term_validation",
        selected_inputs={"label": "cell division", "ontology_family": "go"},
        expected_result_fields={"term_curie": "curie"},
    )
    req_do = _make_request(
        request_id="ont-do",
        binding_id="ont.shared",
        agent_id="ontology_term_validation",
        selected_inputs={"label": "diabetes mellitus", "ontology_family": "disease"},
        expected_result_fields={"term_curie": "curie"},
    )
    rt = runtime_for_schema([req_go, req_do], result_schema=ont_schema)
    rt.seed_prefetched_lookup(
        ["ont-go"],
        tool_name="agr_curation_query",
        arguments={"method": "search_ontology_terms", "term": "cell division"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "GO:0051301", "name": "cell division"}],
            "coverage": {"returned_count": 1, "limit": 25, "result_capped": False, "complete": True},
        },
    )
    rt.seed_prefetched_lookup(
        ["ont-do"],
        tool_name="agr_curation_query",
        arguments={"method": "search_ontology_terms", "term": "diabetes mellitus"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "DOID:9351", "name": "diabetes mellitus"}],
            "coverage": {"returned_count": 1, "limit": 25, "result_capped": False, "complete": True},
        },
    )

    receipts: list[dict[str, Any]] = []
    import src.lib.validation_history.runtime as hist_rt

    monkeypatch.setattr(
        hist_rt,
        "record_fast_path_runner_receipt",
        lambda **kw: receipts.append(deepcopy(kw)),
    )

    outcomes = screen_fast_path_requests(
        requests=[req_go, req_do],
        bindings_by_request_id={
            "ont-go": SimpleNamespace(route_value=None),
            "ont-do": SimpleNamespace(route_value=None),
        },
        compact_runtime=rt,
        seeded_ids={"ont-go", "ont-do"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )
    assert outcomes["ont-go"].accepted is True
    assert outcomes["ont-do"].accepted is True

    # Two distinct rubrics -> TWO distinct runner_receipts, each 100% self-consistent!
    assert len(receipts) == 2
    by_rubric = {r["rubric_id"]: r for r in receipts}
    assert set(by_rubric.keys()) == {"alliance.ontology_term", "alliance.ontology_term.disease"}
    assert by_rubric["alliance.ontology_term"]["request_ids"] == ["ont-go"]
    assert [o["request_id"] for o in by_rubric["alliance.ontology_term"]["outcomes"]] == ["ont-go"]
    assert by_rubric["alliance.ontology_term.disease"]["request_ids"] == ["ont-do"]
    assert [o["request_id"] for o in by_rubric["alliance.ontology_term.disease"]["outcomes"]] == ["ont-do"]

    # Also verify content-free inline reference_sources on emitted TraceReview events!
    fp_events = [e for e in events if e["event_type"] == FAST_PATH_EVENT_TYPE]
    assert len(fp_events) == 2
    for ev in fp_events:
        preview = ev["output_summary"]
        winner_ref = preview["winner_record_ref"]
        assert winner_ref in preview["reference_sources"]
        assert preview["reference_sources"][winner_ref] == [
            {
                "tool_name": "agr_curation_query",
                "method": "search_ontology_terms",
                "lookup_status": "success",
            }
        ]
        serialized = json.dumps(preview)
        assert "GO:0051301" not in serialized
        assert "DOID:9351" not in serialized
        assert "cell division" not in serialized
        assert "diabetes mellitus" not in serialized


def test_missing_allele_group_rules_directory_raises_file_not_found(monkeypatch, tmp_path):
    from agr_ai_curation_alliance import compact_contracts as cc

    cc._load_allele_group_rule_content.cache_clear()
    monkeypatch.setattr(cc, "_ALLELE_GROUP_RULES_DIR", tmp_path / "does_not_exist")
    try:
        with pytest.raises(FileNotFoundError, match="Allele group rules directory not found"):
            cc._load_allele_group_rule_content("MGI")
    finally:
        cc._load_allele_group_rule_content.cache_clear()


def test_all_alliance_fast_path_rubrics_encode_valid_gemini_question_ids():
    """Every Alliance rubric family must produce valid Gemini Decisions question IDs."""
    from agr_ai_curation_alliance import compact_contracts as cc
    from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord
    from src.lib.domain_packs.validation_fast_path import _build_order_envelope_and_questions
    from src.schemas.domain_validator import ValidatorCandidate

    cases = [
        ("ControlledVocabularyValidationResult", {"vocabulary": "topic"}, None),
        ("DataProviderValidationResult", {"data_provider": "WB"}, None),
        ("ReferenceValidationResult", {"identifier": "PMID:12345"}, None),
        ("OntologyTermValidationResult", {"ontology_family": "go"}, None),
        ("OntologyTermValidationResult", {"ontology_family": "disease"}, None),
        ("GeneResultEnvelope", {"symbol": "daf-2", "taxon": "NCBITaxon:6239"}, None),
        ("AlleleResultEnvelope", {"symbol": "vg 1", "data_provider": "FB"}, ["FB"]),
        ("AgmValidationResult", {"name": "N2", "taxon": "NCBITaxon:6239"}, None),
    ]
    records = [
        (
            f"R{i}",
            CanonicalValidatorRecord(
                candidate=ValidatorCandidate(
                    value=f"ID:{i}",
                    label=f"label-{i}",
                ),
                values={"curie": f"ID:{i}", "symbol": f"sym-{i}"},
            ),
        )
        for i in range(1, 6)
    ]

    seen_rubric_ids: set[str] = set()
    for schema_name, inputs, groups in cases:
        req = _make_request(
            request_id=f"req-encode-{schema_name}",
            selected_inputs=inputs,
            expected_result_fields={"curie": "curie"},
        )
        rubric = cc._build_fast_path_rubric(
            schema_name, req, authenticated_groups=groups
        )
        assert rubric is not None, f"Expected fast-path rubric for {schema_name}"
        seen_rubric_ids.add(rubric.rubric_id)
        for count in (1, 5):
            for order in ("forward", "reversed"):
                prepared = _build_order_envelope_and_questions(
                    request=req,
                    rubric=rubric,
                    labelled_records=records[:count],
                    corroboration_asked=rubric.corroboration_predicate is not None,
                    order=order,
                )
                encoded = encode_gemini_questions(prepared.questions)
                assert len(encoded) == len(prepared.questions)
    assert "alliance.ontology_term.disease" in seen_rubric_ids
    assert len(seen_rubric_ids) == len(cases)


# ---------------------------------------------------------------------------
# 7. KANBAN-2346 fast-path tuning regression tests
# ---------------------------------------------------------------------------


def test_balanced_a_default_thresholds(monkeypatch):
    for key in (
        "VALIDATION_FAST_PATH_MAX_CANDIDATES",
        "VALIDATION_FAST_PATH_MAX_INPUT_CHARS",
        "VALIDATION_FAST_PATH_MIN_WINNER_MATCH",
        "VALIDATION_FAST_PATH_MIN_WINNER_CHOICE",
        "VALIDATION_FAST_PATH_MAX_RISK",
        "VALIDATION_FAST_PATH_MIN_CORROBORATION",
        "VALIDATION_FAST_PATH_MIN_REASON_CHOICE",
        "VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN",
        "VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH",
    ):
        monkeypatch.delenv(key, raising=False)
    thresholds = load_fast_path_thresholds()
    assert thresholds.max_candidates == 25
    assert thresholds.max_input_chars == 80000
    assert thresholds.min_winner_match == pytest.approx(0.90)
    assert thresholds.min_winner_choice == pytest.approx(0.85)
    assert thresholds.max_risk == pytest.approx(0.10)
    assert thresholds.min_corroboration == pytest.approx(0.85)
    assert thresholds.min_reason_choice == pytest.approx(0.60)
    assert thresholds.min_runner_up_margin == pytest.approx(0.40)
    assert thresholds.max_runner_up_match == pytest.approx(0.30)


def test_standard_reason_and_exclusion_aggregation_and_safety_escalations(monkeypatch):
    _capture_trace_events(monkeypatch)
    schema = get_agent_schema("GeneResultEnvelope")

    def _run_gene_2cand(responder):
        _patch_transport(monkeypatch, _FakeDecisionsTransport(responder))
        req = _make_request(
            request_id="agg-1",
            agent_id="gene_validation",
            selected_inputs={"mention": "Shh", "data_provider": "MGI"},
            expected_result_fields={"gene_id": "gene_id"},
        )
        rt = runtime_for_schema([req], result_schema=schema)
        rt.seed_prefetched_lookup(
            ["agg-1"],
            tool_name="agr_curation_query",
            arguments={"method": "search_genes", "gene_symbol": "Shh", "data_provider": "MGI"},
            payload={
                "status": "ok",
                "lookup_status": "ambiguous",
                "data": [
                    {"curie": "MGI:98297", "symbol": "Shh", "taxon": "NCBITaxon:10090", "match_type": "exact"},
                    {"curie": "MGI:99999", "symbol": "Shh2", "taxon": "NCBITaxon:10090", "match_type": "synonym"},
                ],
                "coverage": {"complete": True, "result_capped": False, "returned_count": 2},
            },
        )
        return screen_fast_path_requests(
            requests=[req],
            bindings_by_request_id={"agg-1": SimpleNamespace(route_value=None)},
            compact_runtime=rt,
            seeded_ids={"agg-1"},
            finalization_checker=_validator_result_finalization_feedback,
            mode="enforce",
        )["agg-1"]

    def _make_custom_probs_responder(
        *,
        fwd_reason_probs: dict[str, float],
        rev_reason_probs: dict[str, float],
        fwd_r2_assess_probs: dict[str, float],
        rev_r2_assess_probs: dict[str, float],
    ):
        base = _clear_winner_responder(winner_label="R1")

        def _respond(input_text: str, questions: list[dict[str, Any]]) -> DecisionsCallResult:
            env = json.loads(input_text)
            is_rev = env["candidates"][0]["candidate_id"] != "R1"
            res = base(input_text, questions)
            new_answers: list[dict[str, Any]] = []
            for ans in res.answers:
                if ans["name"] == "reason":
                    dist = rev_reason_probs if is_rev else fwd_reason_probs
                    choices = [p["value"] for p in ans["probabilities"]]
                    new_answers.append(
                        {
                            "name": "reason",
                            "type": "choice",
                            "probabilities": [
                                {"value": c, "probability": dist.get(c, 0.0)} for c in choices
                            ],
                        }
                    )
                elif ans["name"] == "assess__R2":
                    dist = rev_r2_assess_probs if is_rev else fwd_r2_assess_probs
                    choices = [p["value"] for p in ans["probabilities"]]
                    new_answers.append(
                        {
                            "name": "assess__R2",
                            "type": "choice",
                            "probabilities": [
                                {"value": c, "probability": dist.get(c, 0.0)} for c in choices
                            ],
                        }
                    )
                else:
                    new_answers.append(ans)
            return DecisionsCallResult(
                answers=new_answers,
                usage=res.usage,
                request_id=res.request_id,
            )

        return _respond

    # 1. Split standard winner reasons + split standard exclusion reasons across orders -> ACCEPTS!
    out_ok = _run_gene_2cand(
        _make_custom_probs_responder(
            fwd_reason_probs={
                "selected_official_designation": 0.48,
                "selected_confirmed_synonym": 0.44,
                "selected_direct_identifier": 0.04,
                CUSTOM_REASON_CHOICE: 0.04,
            },
            rev_reason_probs={
                "selected_confirmed_synonym": 0.50,
                "selected_official_designation": 0.40,
                "selected_direct_identifier": 0.05,
                CUSTOM_REASON_CHOICE: 0.05,
            },
            fwd_r2_assess_probs={
                "excluded_different_identity": 0.45,
                "excluded_incompatible_context": 0.40,
                "excluded_different_design": 0.05,
                "excluded_different_specificity": 0.03,
                "excluded_different_role": 0.02,
                ASSESS_SELECTED_MATCH_CHOICE: 0.01,
                ASSESS_PLAUSIBLE_CHOICE: 0.02,
                ASSESS_CUSTOM_CHOICE: 0.02,
            },
            rev_r2_assess_probs={
                "excluded_incompatible_context": 0.48,
                "excluded_different_identity": 0.42,
                "excluded_different_design": 0.04,
                "excluded_different_specificity": 0.02,
                "excluded_different_role": 0.01,
                ASSESS_SELECTED_MATCH_CHOICE: 0.01,
                ASSESS_PLAUSIBLE_CHOICE: 0.01,
                ASSESS_CUSTOM_CHOICE: 0.01,
            },
        )
    )
    assert out_ok.accepted is True
    assert out_ok.order_disagreement is False
    # selected_confirmed_synonym sum = 0.94 > selected_official_designation sum = 0.88
    assert out_ok.selected_reason_code == "selected_confirmed_synonym"
    assert out_ok.scores["reason_choice"] == pytest.approx(0.95)
    # excluded_incompatible_context sum = 0.88 > excluded_different_identity sum = 0.87
    excluded_cands = [
        c for c in out_ok.accepted_result.candidates
        if c.details["scientific_assessment"]["disposition"] == "excluded"
    ]
    assert len(excluded_cands) == 1
    assert "incompatible" in excluded_cands[0].details["scientific_assessment"]["explanation"].lower()

    # 2. One order picks CUSTOM_REASON_CHOICE -> MUST escalate custom_explanation_required!
    out_custom_reason = _run_gene_2cand(
        _make_custom_probs_responder(
            fwd_reason_probs={
                "selected_official_designation": 0.80,
                "selected_confirmed_synonym": 0.10,
                "selected_direct_identifier": 0.05,
                CUSTOM_REASON_CHOICE: 0.05,
            },
            rev_reason_probs={
                "selected_official_designation": 0.30,
                "selected_confirmed_synonym": 0.10,
                "selected_direct_identifier": 0.05,
                CUSTOM_REASON_CHOICE: 0.55,
            },
            fwd_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
            rev_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
        )
    )
    assert out_custom_reason.accepted is False
    assert "custom_explanation_required" in out_custom_reason.escalation_codes

    # 3. Aggregated standard reason prob < 0.60 -> low_reason_confidence!
    out_low_reason = _run_gene_2cand(
        _make_custom_probs_responder(
            fwd_reason_probs={
                "selected_official_designation": 0.45,
                "selected_confirmed_synonym": 0.10,
                "selected_direct_identifier": 0.02,
                CUSTOM_REASON_CHOICE: 0.43,
            },
            rev_reason_probs={
                "selected_official_designation": 0.80,
                "selected_confirmed_synonym": 0.10,
                "selected_direct_identifier": 0.05,
                CUSTOM_REASON_CHOICE: 0.05,
            },
            fwd_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
            rev_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
        )
    )
    assert out_low_reason.accepted is False
    assert "low_reason_confidence" in out_low_reason.escalation_codes

    # 4. Non-winner safety escalations in ANY single order: plausible, selected_match, custom, low total!
    for bad_rev_assess, expected_code in (
        ({ASSESS_PLAUSIBLE_CHOICE: 0.60, "excluded_different_identity": 0.40}, "plausible_runner_up"),
        ({ASSESS_SELECTED_MATCH_CHOICE: 0.60, "excluded_different_identity": 0.40}, "multiple_selected_assessments"),
        ({ASSESS_CUSTOM_CHOICE: 0.60, "excluded_different_identity": 0.40}, "custom_exclusion_reason"),
        (
            {
                "excluded_different_identity": 0.35,
                "excluded_incompatible_context": 0.20,
                ASSESS_PLAUSIBLE_CHOICE: 0.25,
                ASSESS_CUSTOM_CHOICE: 0.20,
            },
            "low_exclusion_reason_confidence",
        ),
    ):
        out_bad_excl = _run_gene_2cand(
            _make_custom_probs_responder(
                fwd_reason_probs={"selected_official_designation": 0.90, CUSTOM_REASON_CHOICE: 0.10},
                rev_reason_probs={"selected_official_designation": 0.90, CUSTOM_REASON_CHOICE: 0.10},
                fwd_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
                rev_r2_assess_probs=bad_rev_assess,
            )
        )
        assert out_bad_excl.accepted is False
        assert expected_code in out_bad_excl.escalation_codes


    # 5. Exact tie-breaking safety: ties involving safety-critical choices MUST escalate
    #    even when a standard option sorts alphabetically before the safety choice!
    out_reason_tie = _run_gene_2cand(
        _make_custom_probs_responder(
            fwd_reason_probs={
                "selected_official_designation": 0.40,
                "selected_confirmed_synonym": 0.20,
                CUSTOM_REASON_CHOICE: 0.40,
            },
            rev_reason_probs={
                "selected_official_designation": 0.90,
                CUSTOM_REASON_CHOICE: 0.10,
            },
            fwd_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
            rev_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
        )
    )
    assert out_reason_tie.accepted is False
    assert "custom_explanation_required" in out_reason_tie.escalation_codes

    for tied_assess, expected_code in (
        (
            {
                "excluded_different_identity": 0.375,
                "excluded_incompatible_context": 0.25,
                ASSESS_PLAUSIBLE_CHOICE: 0.375,
            },
            "plausible_runner_up",
        ),
        (
            {
                "excluded_different_identity": 0.375,
                "excluded_incompatible_context": 0.25,
                ASSESS_SELECTED_MATCH_CHOICE: 0.375,
            },
            "multiple_selected_assessments",
        ),
        (
            {
                "excluded_different_identity": 0.375,
                "excluded_incompatible_context": 0.25,
                ASSESS_CUSTOM_CHOICE: 0.375,
            },
            "custom_exclusion_reason",
        ),
    ):
        out_tie = _run_gene_2cand(
            _make_custom_probs_responder(
                fwd_reason_probs={"selected_official_designation": 0.90, CUSTOM_REASON_CHOICE: 0.10},
                rev_reason_probs={"selected_official_designation": 0.90, CUSTOM_REASON_CHOICE: 0.10},
                fwd_r2_assess_probs={"excluded_different_identity": 0.90, ASSESS_CUSTOM_CHOICE: 0.10},
                rev_r2_assess_probs=tied_assess,
            )
        )
        assert out_tie.accepted is False
        assert expected_code in out_tie.escalation_codes


def test_allele_unconfirmed_identity_allowed_and_stripped_while_fuzzy_and_capped_blocked(monkeypatch):
    _capture_trace_events(monkeypatch)
    schema = get_agent_schema("AlleleResultEnvelope")

    # 1. Literal search_alleles row with identity_status="unconfirmed" IS eligible,
    #    stripped from the model-facing candidate record, and ACCEPTS!
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder(corroborated=0.92)))
    req = _make_request(
        request_id="al-unconf",
        agent_id="allele_validation",
        selected_inputs={"mention": "crb[11A22]", "data_provider": "FB"},
        expected_result_fields={"allele_id": "allele_id"},
        evidence=[{"evidence_record_id": "ev1", "verified_quote": "Drosophila crb11A22 mutant"}],
    )
    rt = runtime_for_schema([req], result_schema=schema, authenticated_groups=("FB",))
    rt.seed_prefetched_lookup(
        ["al-unconf"],
        tool_name="agr_curation_query",
        arguments={"method": "search_alleles", "allele_symbol": "crb[11A22]", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {
                    "curie": "FB:FBal0001836",
                    "symbol": "crb<sup>11A22</sup>",
                    "taxon": "NCBITaxon:7227",
                    "match_type": "exact",
                    "identity_status": "unconfirmed",
                }
            ],
            "coverage": {
                "discovered_count": 1,
                "returned_count": 1,
                "discovery_capped": False,
                "display_capped": False,
                "detail_missing_count": 0,
                "source_failed": False,
                "retrieval_method": "literal",
            },
        },
    )
    out = screen_fast_path_requests(
        requests=[req],
        bindings_by_request_id={"al-unconf": SimpleNamespace(route_value="allele")},
        compact_runtime=rt,
        seeded_ids={"al-unconf"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-unconf"]
    assert out.accepted is True
    assert out.rubric_version == "alliance-fast-path-v2"
    assert len(transport.calls) == 2
    for call in transport.calls:
        env = json.loads(call["input_text"])
        assert "identity_status" not in env["candidates"][0]["record"]

    # 2. result_capped=True on search_alleles is STILL ineligible (0 Gemini calls).
    calls_before = len(transport.calls)
    req_capped = _make_request(
        request_id="al-rcap",
        agent_id="allele_validation",
        selected_inputs={"mention": "crb[11A22]", "data_provider": "FB"},
        expected_result_fields={"allele_id": "allele_id"},
    )
    rt_capped = runtime_for_schema([req_capped], result_schema=schema)
    rt_capped.seed_prefetched_lookup(
        ["al-rcap"],
        tool_name="agr_curation_query",
        arguments={"method": "search_alleles", "allele_symbol": "crb[11A22]", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [
                {
                    "curie": "FB:FBal0001836",
                    "symbol": "crb<sup>11A22</sup>",
                    "taxon": "NCBITaxon:7227",
                    "match_type": "exact",
                    "identity_status": "unconfirmed",
                }
            ],
            "coverage": {
                "discovered_count": 1,
                "returned_count": 1,
                "discovery_capped": False,
                "display_capped": False,
                "result_capped": True,
                "detail_missing_count": 0,
                "source_failed": False,
                "retrieval_method": "literal",
            },
        },
    )
    out_capped = screen_fast_path_requests(
        requests=[req_capped],
        bindings_by_request_id={"al-rcap": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_capped,
        seeded_ids={"al-rcap"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-rcap"]
    assert out_capped.decision == "ineligible"
    assert "incomplete_or_fuzzy_allele_search" in out_capped.escalation_codes
    assert len(transport.calls) == calls_before


def test_gene_and_ontology_result_capped_allowed_while_failed_or_error_rejected(monkeypatch):
    _capture_trace_events(monkeypatch)
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))

    # 1. Gene search_genes with result_capped=True, complete=False, detail_missing_count=2 -> ACCEPTS!
    gene_schema = get_agent_schema("GeneResultEnvelope")
    req_gene = _make_request(
        request_id="gene-capped",
        agent_id="gene_validation",
        selected_inputs={"mention": "crb", "data_provider": "FB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt_gene = runtime_for_schema([req_gene], result_schema=gene_schema)
    rt_gene.seed_prefetched_lookup(
        ["gene-capped"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "crb", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [{"curie": "FB:FBgn0259685", "symbol": "crb", "taxon": "NCBITaxon:7227"}],
            "coverage": {
                "returned_count": 1,
                "detail_missing_count": 2,
                "source_failed": False,
                "result_capped": True,
                "complete": False,
            },
        },
    )
    out_gene = screen_fast_path_requests(
        requests=[req_gene],
        bindings_by_request_id={"gene-capped": SimpleNamespace(route_value=None)},
        compact_runtime=rt_gene,
        seeded_ids={"gene-capped"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["gene-capped"]
    assert out_gene.accepted is True

    # 2. Gene search_genes with 0-hit primary (not_found) + successful fallback -> ACCEPTS!
    req_fb = _make_request(
        request_id="gene-fallback",
        agent_id="gene_validation",
        selected_inputs={"mention": "crumbs (crb)", "data_provider": "FB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt_fb = runtime_for_schema([req_fb], result_schema=gene_schema)
    rt_fb.seed_prefetched_lookup(
        ["gene-fallback"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "crumbs (crb)", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "not_found",
            "data": [],
            "coverage": {"returned_count": 0, "source_failed": False, "result_capped": False, "complete": True},
        },
        call_id="prefetch:primary-0",
    )
    rt_fb.seed_prefetched_lookup(
        ["gene-fallback"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "crb", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "FB:FBgn0259685", "symbol": "crb", "taxon": "NCBITaxon:7227"}],
            "coverage": {"returned_count": 1, "source_failed": False, "result_capped": False, "complete": True},
        },
        call_id="prefetch:fallback-1",
    )
    out_fb = screen_fast_path_requests(
        requests=[req_fb],
        bindings_by_request_id={"gene-fallback": SimpleNamespace(route_value=None)},
        compact_runtime=rt_fb,
        seeded_ids={"gene-fallback"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["gene-fallback"]
    assert out_fb.accepted is True

    # 3. Gene search_genes with source_failed=True -> INELIGIBLE (0 Gemini calls).
    calls_before = len(transport.calls)
    req_gene_fail = _make_request(
        request_id="gene-fail",
        agent_id="gene_validation",
        selected_inputs={"mention": "crb", "data_provider": "FB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt_gene_fail = runtime_for_schema([req_gene_fail], result_schema=gene_schema)
    rt_gene_fail.seed_prefetched_lookup(
        ["gene-fail"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes", "gene_symbol": "crb", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [{"curie": "FB:FBgn0259685", "symbol": "crb", "taxon": "NCBITaxon:7227"}],
            "coverage": {"returned_count": 1, "source_failed": True, "result_capped": False, "complete": False},
        },
    )
    out_gene_fail = screen_fast_path_requests(
        requests=[req_gene_fail],
        bindings_by_request_id={"gene-fail": SimpleNamespace(route_value=None)},
        compact_runtime=rt_gene_fail,
        seeded_ids={"gene-fail"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["gene-fail"]
    assert out_gene_fail.decision == "ineligible"
    assert "capped_or_failed_lookup" in out_gene_fail.escalation_codes
    assert len(transport.calls) == calls_before

    # 4. Ontology search_anatomy_terms with result_capped=True, truncated=True, complete=False -> ACCEPTS!
    ont_schema = get_agent_schema("OntologyTermValidationResult")
    req_ont = _make_request(
        request_id="ont-capped",
        agent_id="ontology_term_validation",
        selected_inputs={"label": "embryo", "ontology_family": "anatomy", "data_provider": "FB"},
        expected_result_fields={"term_curie": "curie"},
    )
    rt_ont = runtime_for_schema([req_ont], result_schema=ont_schema)
    rt_ont.seed_prefetched_lookup(
        ["ont-capped"],
        tool_name="agr_curation_query",
        arguments={"method": "search_anatomy_terms", "term": "embryo", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [{"curie": "FBbt:00000052", "name": "embryo"}],
            "coverage": {"returned_count": 1, "limit": 25, "result_capped": True, "truncated": True, "complete": False},
        },
    )
    out_ont = screen_fast_path_requests(
        requests=[req_ont],
        bindings_by_request_id={"ont-capped": SimpleNamespace(route_value=None)},
        compact_runtime=rt_ont,
        seeded_ids={"ont-capped"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ont-capped"]
    assert out_ont.accepted is True

    # 5. Ontology search with source_failed=True -> INELIGIBLE (0 Gemini calls).
    calls_before = len(transport.calls)
    req_ont_fail = _make_request(
        request_id="ont-fail",
        agent_id="ontology_term_validation",
        selected_inputs={"label": "embryo", "ontology_family": "anatomy", "data_provider": "FB"},
        expected_result_fields={"term_curie": "curie"},
    )
    rt_ont_fail = runtime_for_schema([req_ont_fail], result_schema=ont_schema)
    rt_ont_fail.seed_prefetched_lookup(
        ["ont-fail"],
        tool_name="agr_curation_query",
        arguments={"method": "search_anatomy_terms", "term": "embryo", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": [{"curie": "FBbt:00000052", "name": "embryo"}],
            "coverage": {"returned_count": 1, "source_failed": True, "result_capped": False, "complete": False},
        },
    )
    out_ont_fail = screen_fast_path_requests(
        requests=[req_ont_fail],
        bindings_by_request_id={"ont-fail": SimpleNamespace(route_value=None)},
        compact_runtime=rt_ont_fail,
        seeded_ids={"ont-fail"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["ont-fail"]
    assert out_ont_fail.decision == "ineligible"
    assert "capped_or_failed_lookup" in out_ont_fail.escalation_codes
    assert len(transport.calls) == calls_before


def test_rubric_v2_version_and_cv_allele_calibration_wording():
    from agr_ai_curation_alliance import compact_contracts as cc

    cv_req = _make_request(
        request_id="rub-cv",
        agent_id="controlled_vocabulary_validation",
        selected_inputs={"vocabulary": "Disease Relation", "term_name": "is_model_of"},
    )
    cv_rubric = cc._build_fast_path_rubric("ControlledVocabularyValidationResult", cv_req)
    assert cv_rubric is not None
    assert cv_rubric.version == "alliance-fast-path-v2"
    assert "subset membership filtering" in cv_rubric.common_instructions.lower()
    assert "verbatim in the paper text" in cv_rubric.common_instructions.lower()
    assert "subset membership filtering" in cv_rubric.identity_criteria.lower()
    assert "verbatim in the paper text" in cv_rubric.identity_criteria.lower()

    al_req = _make_request(
        request_id="rub-al",
        agent_id="allele_validation",
        selected_inputs={"mention": "crb 11A22", "data_provider": "FB"},
    )
    al_rubric = cc._build_fast_path_rubric("AlleleResultEnvelope", al_req, authenticated_groups=("FB",))
    assert al_rubric is not None
    assert al_rubric.version == "alliance-fast-path-v2"
    assert al_rubric.sanitize_candidate_record is not None
    assert "<sup>" in al_rubric.common_instructions
    assert "stock/catalog" in al_rubric.common_instructions.lower()
    assert "<sup>" in al_rubric.identity_criteria
    assert "<sup>" in (al_rubric.corroboration_predicate.instructions if al_rubric.corroboration_predicate else "")
    assert al_rubric.sanitize_candidate_record({"curie": "FB:FBal1", "identity_status": "unconfirmed"}) == {
        "curie": "FB:FBal1"
    }
    assert al_rubric.sanitize_candidate_record({"curie": "FB:FBal1", "identity_status": "confirmed"}) == {
        "curie": "FB:FBal1",
        "identity_status": "confirmed",
    }


def test_exact_gene_symbol_incomplete_allele_id_source_failed_and_gene_bulk_capped_rejected(monkeypatch):
    _capture_trace_events(monkeypatch)
    transport = _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))

    # 1. get_gene_by_exact_symbol with complete=False -> ineligible (0 Gemini calls).
    gene_schema = get_agent_schema("GeneResultEnvelope")
    req_exact = _make_request(
        request_id="gene-exact-inc",
        agent_id="gene_validation",
        selected_inputs={"mention": "crb", "data_provider": "FB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt_exact = runtime_for_schema([req_exact], result_schema=gene_schema)
    rt_exact.seed_prefetched_lookup(
        ["gene-exact-inc"],
        tool_name="agr_curation_query",
        arguments={"method": "get_gene_by_exact_symbol", "gene_symbol": "crb", "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": [{"curie": "FB:FBgn0259685", "symbol": "crb", "taxon": "NCBITaxon:7227"}],
            "coverage": {"returned_count": 1, "source_failed": False, "result_capped": False, "complete": False},
        },
    )
    out_exact = screen_fast_path_requests(
        requests=[req_exact],
        bindings_by_request_id={"gene-exact-inc": SimpleNamespace(route_value=None)},
        compact_runtime=rt_exact,
        seeded_ids={"gene-exact-inc"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["gene-exact-inc"]
    assert out_exact.decision == "ineligible"
    assert "incomplete_lookup_coverage" in out_exact.escalation_codes

    # 2. search_genes_bulk with bulk_display_capped=True -> ineligible (0 Gemini calls).
    req_bulk_cap = _make_request(
        request_id="gene-bulk-cap",
        agent_id="gene_validation",
        selected_inputs={"mention": "crb", "data_provider": "FB"},
        expected_result_fields={"gene_id": "gene_id"},
    )
    rt_bulk_cap = runtime_for_schema([req_bulk_cap], result_schema=gene_schema)
    rt_bulk_cap.seed_prefetched_lookup(
        ["gene-bulk-cap"],
        tool_name="agr_curation_query",
        arguments={"method": "search_genes_bulk", "gene_symbols": ["crb"], "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": {
                "items": [
                    {
                        "input": "crb",
                        "status": "ambiguous",
                        "lookup_status": "ambiguous",
                        "results": [{"curie": "FB:FBgn0259685", "symbol": "crb", "taxon": "NCBITaxon:7227"}],
                        "coverage": {
                            "returned_count": 1,
                            "bulk_display_capped": True,
                            "result_capped": True,
                            "source_failed": False,
                            "complete": False,
                        },
                    }
                ]
            },
        },
    )
    out_bulk_cap = screen_fast_path_requests(
        requests=[req_bulk_cap],
        bindings_by_request_id={"gene-bulk-cap": SimpleNamespace(route_value=None)},
        compact_runtime=rt_bulk_cap,
        seeded_ids={"gene-bulk-cap"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["gene-bulk-cap"]
    assert out_bulk_cap.decision == "ineligible"
    assert "capped_or_failed_lookup" in out_bulk_cap.escalation_codes

    # 3. get_allele_by_id with source_failed=True -> ineligible (0 Gemini calls).
    allele_schema = get_agent_schema("AlleleResultEnvelope")
    req_al_id = _make_request(
        request_id="al-id-fail",
        agent_id="allele_validation",
        selected_inputs={"mention": "FB:FBal0001836"},
        expected_result_fields={"allele_id": "allele_id"},
    )
    rt_al_id = runtime_for_schema([req_al_id], result_schema=allele_schema)
    rt_al_id.seed_prefetched_lookup(
        ["al-id-fail"],
        tool_name="agr_curation_query",
        arguments={"method": "get_allele_by_id", "allele_id": "FB:FBal0001836"},
        payload={
            "status": "ok",
            "lookup_status": "success",
            "data": {"curie": "FB:FBal0001836", "symbol": "crb[11A22]", "taxon": "NCBITaxon:7227"},
            "coverage": {"returned_count": 1, "result_capped": False, "source_failed": True, "complete": True},
        },
    )
    out_al_id = screen_fast_path_requests(
        requests=[req_al_id],
        bindings_by_request_id={"al-id-fail": SimpleNamespace(route_value="allele")},
        compact_runtime=rt_al_id,
        seeded_ids={"al-id-fail"},
        finalization_checker=_validator_result_finalization_feedback,
        mode="enforce",
    )["al-id-fail"]
    assert out_al_id.decision == "ineligible"
    assert "incomplete_allele_id_lookup" in out_al_id.escalation_codes
    assert len(transport.calls) == 0


def test_two_pass_zero_hit_background_prefetch_triggers_on_demand_fallback_and_fast_path_accepts(monkeypatch):
    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "true")
    _patch_transport(monkeypatch, _FakeDecisionsTransport(_clear_winner_responder()))

    # Pre-populate active PrefetchStore with a 0-hit primary background lookup.
    store = PrefetchStore()
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={
                "method": "search_genes",
                "gene_symbol": "crumbs (crb)",
                "include_synonyms": True,
                "limit": 20,
                "data_provider": "WB",
            },
            payload={
                "status": "ok",
                "lookup_status": "not_found",
                "data": [],
                "coverage": {"returned_count": 0, "result_capped": False, "source_failed": False, "complete": True},
            },
            duration_ms=1.0,
            ok=True,
        )
    )

    runner_calls: list[dict[str, Any]] = []

    class _FallbackRunner:
        def execute_tool(self, tool_id, *, kwargs=None, **_kw):
            args = dict(kwargs or {})
            runner_calls.append({"tool_id": tool_id, "kwargs": args})
            assert args["method"] == "search_genes"
            assert args["gene_symbol"] == "crb"
            return SimpleNamespace(
                ok=True,
                result={
                    "status": "ok",
                    "lookup_status": "success",
                    "data": [{"curie": "WB:WBGene00000999", "symbol": "crb", "taxon": "NCBITaxon:6239"}],
                    "coverage": {"returned_count": 1, "result_capped": False, "source_failed": False, "complete": True},
                },
            )

    import src.lib.agent_studio.catalog_service as cat_mod

    monkeypatch.setattr(cat_mod, "get_package_tool_runner", lambda: _FallbackRunner())

    job = _make_gene_job(
        "two-pass-1",
        "crumbs (crb)",
        extra_inputs={"proposed_symbol": "crb"},
    )
    with active_prefetch_store(store):
        res = _execute_validator_run_group_uncaptured(
            _ValidatorRunGroup(dedupe_group_indexes=(0,)),
            grouped_jobs=[[job]],
            agent_runner=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Terra must not be called")),
            batch_runner=lambda *_a, **_kw: [],
            event_emitter=None,
        )

    assert len(runner_calls) == 1
    assert runner_calls[0]["kwargs"]["gene_symbol"] == "crb"
    assert res.validator_agent_run_count == 0
    resolved = res.dedupe_group_results[0][0]
    assert resolved.is_resolved is True
    assert resolved.resolved_values["gene_id"] == "WB:WBGene00000999"
    assert len(resolved.lookup_attempts) == 2
    assert len(resolved.candidates) == 1


# ---------------------------------------------------------------------------
# 7. File-backed prompt & group-rule override provenance (ALL-1974)
# ---------------------------------------------------------------------------


class _InMemoryPromptQuery:
    def __init__(self, rows: list[Any]):
        self._rows = list(rows)

    def filter(self, *clauses, **_kwargs):
        matched = list(self._rows)
        for clause in clauses:
            left = getattr(clause, "left", None)
            if left is not None:
                attr = getattr(left, "key", None) or getattr(left, "name", None)
                right = getattr(clause, "right", None)
                expected = getattr(right, "value", None)
                matched = [row for row in matched if getattr(row, attr, None) == expected]
            else:
                attr = getattr(clause, "key", None) or getattr(clause, "name", None)
                if attr:
                    matched = [row for row in matched if bool(getattr(row, attr, False))]
        return _InMemoryPromptQuery(matched)

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _InMemoryPromptSession:
    """Minimal DB session stub driving real prompt_loader + prompt_cache init."""

    def __init__(self):
        self.rows: list[Any] = []

    def query(self, _model):
        return _InMemoryPromptQuery(self.rows)

    def add(self, row: Any):
        self.rows.append(row)

    def commit(self):
        return None

    def rollback(self):
        return None

    def execute(self, *_args, **_kwargs):
        raise RuntimeError("non-PostgreSQL test session")


def _make_allele_job(
    req_id: str,
    symbol: str,
    *,
    data_provider: str = "MGI",
    extra_inputs: dict[str, Any] | None = None,
) -> ValidatorDispatchJob:
    inputs = {
        "mention": symbol,
        "allele_symbol": symbol,
        "gene_symbol": "Arntl",
        "data_provider": data_provider,
        **(extra_inputs or {}),
    }
    req = _make_request(
        request_id=req_id,
        binding_id="allele.symbol",
        agent_id="allele_validation",
        selected_inputs=inputs,
        expected_result_fields={"allele_id": "allele_id"},
    )
    agent_binding_ref = SimpleNamespace(
        package_id=req.validator_agent.package_id,
        agent_id=req.validator_agent.agent_id,
        to_dict=lambda: req.validator_agent.model_dump(mode="json"),
    )
    binding = SimpleNamespace(
        binding_id="allele.symbol",
        route_value=None,
        raw={},
        batch_enabled=True,
        batch_max_size=8,
        batch_family="allele",
        validator_agent=agent_binding_ref,
        preflight_policy=None,
    )
    match = SimpleNamespace(binding=binding)
    return ValidatorDispatchJob(match=match, request=req, dispatch_context={})


def _terra_allele_result(
    req: DomainValidationRequest, curie: str
) -> DomainValidatorResultBase:
    schema = get_agent_schema("AlleleResultEnvelope")
    return schema.model_validate(
        {
            "status": "resolved",
            "request_id": req.request_id,
            "validator_binding_id": req.validator_binding_id,
            "validator_agent": req.validator_agent.model_dump(mode="json"),
            "target": req.target.model_dump(mode="json"),
            "resolved_values": {"allele_id": curie},
            "resolved_objects": [],
            "missing_expected_fields": [],
            "candidates": [],
            "lookup_attempts": [],
            "search_summary": {
                "discovered_count": 0,
                "displayed_count": 0,
                "assessed_count": 0,
                "retained_count": 0,
                "resolved_count": 0,
                "search_incomplete": False,
            },
            "allele_candidates": [],
            "explanation": "Terra resolved allele.",
            "curator_message": "Terra resolved allele.",
        },
        context={"domain_validation_request": req},
    )


def _load_real_bundles_and_prompt_cache(monkeypatch, runtime_config_dir):
    """Run real agent_loader + prompt_loader + prompt_cache against ``runtime_config_dir``."""
    from pathlib import Path

    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache

    repo_root = Path(__file__).resolve().parents[5]
    packages_dir = repo_root / "packages"
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(packages_dir))
    monkeypatch.setenv("AGR_RUNTIME_CONFIG_DIR", str(runtime_config_dir))

    agent_loader.load_agent_definitions(force_reload=True)
    session = _InMemoryPromptSession()
    prompt_loader.load_prompts(db=session, force_reload=True)
    prompt_cache.initialize(session)
    return session


def _seed_gene_prefetch_store(symbol: str = "daf-16", provider: str = "WB") -> PrefetchStore:
    store = PrefetchStore()
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={
                "method": "search_genes",
                "gene_symbol": symbol,
                "include_synonyms": True,
                "limit": 20,
                "data_provider": provider,
            },
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [
                    {
                        "curie": "WB:WBGene00000912",
                        "symbol": symbol,
                        "taxon": "NCBITaxon:6239",
                    }
                ],
                "coverage": {
                    "returned_count": 1,
                    "result_capped": False,
                    "complete": True,
                },
            },
            duration_ms=1.0,
            ok=True,
        )
    )
    return store


def _seed_allele_prefetch_store(
    symbol: str = "Arntl<tm1Bra>",
    curie: str = "MGI:3718499",
    provider: str = "MGI",
) -> PrefetchStore:
    store = PrefetchStore()
    store.put(
        PrefetchRecord(
            tool_id="agr_curation_query",
            arguments={
                "method": "search_alleles",
                "allele_symbol": symbol,
                "data_provider": provider,
            },
            payload={
                "status": "ok",
                "lookup_status": "success",
                "data": [
                    {
                        "curie": curie,
                        "symbol": symbol,
                        "associated_gene_symbol": "Arntl",
                        "taxon": "NCBITaxon:10090",
                    }
                ],
                "coverage": {
                    "returned_count": 1,
                    "discovered_count": 1,
                    "discovery_capped": False,
                    "display_capped": False,
                    "result_capped": False,
                    "complete": True,
                },
            },
            duration_ms=1.0,
            ok=True,
        )
    )
    return store


@pytest.mark.usefixtures("expect_no_runtime_reports")
def test_file_backed_base_prompt_override_bypasses_fast_path_and_runs_ordinary_validator(
    monkeypatch, tmp_path
):
    """A real runtime/config/agents/<agent>/prompt.yaml override bypasses fast-path screening."""
    import src.lib.agent_studio.catalog_service as cat_mod
    import src.lib.domain_packs.validation_prefetch as vp_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        _capture_trace_events(monkeypatch)
        monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
        monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
        monkeypatch.setattr(vp_mod, "_default_tool_policy_checker", lambda _tools: None)

        fake_gene_agent = SimpleNamespace(
            agent_key="gene_validation",
            visibility="system",
            group_prompt_overrides={},
            group_rules_enabled=True,
            tool_ids=["agr_curation_query"],
            group_tool_policy={},
        )
        monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda _k, _kw: fake_gene_agent)

        # 1. Baseline: no file-backed overrides -> canonical bundled prompt + WB group rule runs fast-path.
        clean_config = tmp_path / "clean_runtime_config"
        clean_config.mkdir()
        _load_real_bundles_and_prompt_cache(monkeypatch, clean_config)

        transport_clean = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        job = _make_gene_job("ovr-base-1", "daf-16")
        with active_prefetch_store(_seed_gene_prefetch_store()):
            res_clean = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[job]],
                agent_runner=lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("Ordinary validator must not run when canonical fast-path accepts")
                ),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("WB",)),
            )
        assert res_clean.validator_agent_run_count == 0
        assert res_clean.dedupe_group_results[0][0].resolved_values["gene_id"] == "WB:WBGene00000912"
        assert len(transport_clean.calls) > 0

        # 2. Add a real file-backed base prompt override -> fast-path must bypass completely.
        override_config = tmp_path / "override_base_config"
        gene_override_dir = override_config / "agents" / "gene"
        gene_override_dir.mkdir(parents=True)
        (gene_override_dir / "prompt.yaml").write_text(
            "agent_id: gene_validation\n"
            "system_agent_key: gene_validation\n"
            "content: |\n"
            "  Deployment-specific gene validation instructions that override bundled policy.\n",
            encoding="utf-8",
        )
        _load_real_bundles_and_prompt_cache(monkeypatch, override_config)

        authorized, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "gene_validation",
            authenticated_groups=("WB",),
            supported_prompt_source_file="packages/agr.alliance/agents/gene/prompt.yaml",
        )
        assert authorized is False
        assert tools == frozenset()
        assert reason == "file_backed_prompt_override_active"

        transport_override = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_gene_prefetch_store()):
            res_override = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[job]],
                agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:ORDINARY_BASE_OVERRIDE"),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("WB",)),
            )
        assert len(transport_override.calls) == 0
        assert res_override.validator_agent_run_count == 1
        assert (
            res_override.dedupe_group_results[0][0].resolved_values["gene_id"]
            == "WB:ORDINARY_BASE_OVERRIDE"
        )
    finally:
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


@pytest.mark.usefixtures("expect_no_runtime_reports")
def test_file_backed_group_rule_override_bypasses_fast_path_only_for_active_overridden_group(
    monkeypatch, tmp_path
):
    """File-backed group-rule overrides bypass fast-path when active while canonical rules still run."""
    import src.lib.agent_studio.catalog_service as cat_mod
    import src.lib.domain_packs.validation_prefetch as vp_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        _capture_trace_events(monkeypatch)
        monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
        monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
        monkeypatch.setattr(vp_mod, "_default_tool_policy_checker", lambda _tools: None)

        fake_agents = {
            "allele_validation": SimpleNamespace(
                agent_key="allele_validation",
                visibility="system",
                group_prompt_overrides={},
                group_rules_enabled=True,
                tool_ids=["agr_curation_query"],
                group_tool_policy={},
            ),
            "gene_validation": SimpleNamespace(
                agent_key="gene_validation",
                visibility="system",
                group_prompt_overrides={},
                group_rules_enabled=True,
                tool_ids=["agr_curation_query"],
                group_tool_policy={},
            ),
        }
        monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda key, _kw: fake_agents.get(key))

        # 1. Canonical bundled allele MGI group rule runs fast-path cleanly.
        clean_config = tmp_path / "clean_group_config"
        clean_config.mkdir()
        _load_real_bundles_and_prompt_cache(monkeypatch, clean_config)

        allele_job_mgi = _make_allele_job("ovr-grp-mgi-clean", "Arntl<tm1Bra>", data_provider="MGI")
        transport_clean = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_allele_prefetch_store()):
            res_clean = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[allele_job_mgi]],
                agent_runner=lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("Ordinary validator must not run for canonical bundled MGI rules")
                ),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("MGI",)),
            )
        assert res_clean.validator_agent_run_count == 0
        assert res_clean.dedupe_group_results[0][0].resolved_values["allele_id"] == "MGI:3718499"
        assert len(transport_clean.calls) > 0

        # 2. Override bundled allele MGI group rule AND add a new allele WB group rule + override gene WB rule.
        override_config = tmp_path / "override_group_config"
        allele_rules_dir = override_config / "agents" / "allele" / "group_rules"
        allele_rules_dir.mkdir(parents=True)
        (allele_rules_dir / "mgi.yaml").write_text(
            "group_id: MGI\n"
            "content: |\n"
            "  Deployment-specific MGI allele curation policy override.\n",
            encoding="utf-8",
        )
        (allele_rules_dir / "wb.yaml").write_text(
            "group_id: WB\n"
            "content: |\n"
            "  Deployment-specific WB allele curation policy not bundled in agr.alliance.\n",
            encoding="utf-8",
        )
        gene_rules_dir = override_config / "agents" / "gene" / "group_rules"
        gene_rules_dir.mkdir(parents=True)
        (gene_rules_dir / "wb.yaml").write_text(
            "group_id: WB\n"
            "content: |\n"
            "  Deployment-specific WB gene curation policy override.\n",
            encoding="utf-8",
        )
        _load_real_bundles_and_prompt_cache(monkeypatch, override_config)

        # 2a. Active MGI group on allele_validation -> bypassed, zero fast-path calls, ordinary validator runs.
        transport_mgi = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_allele_prefetch_store()):
            res_mgi = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[allele_job_mgi]],
                agent_runner=lambda req, *, binding: _terra_allele_result(req, "MGI:ORDINARY_OVERRIDE"),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("MGI",)),
            )
        assert len(transport_mgi.calls) == 0
        assert res_mgi.validator_agent_run_count == 1
        assert res_mgi.dedupe_group_results[0][0].resolved_values["allele_id"] == "MGI:ORDINARY_OVERRIDE"

        # 2b. Active WB group on allele_validation (newly added file-backed rule) -> bypassed!
        allele_job_wb = _make_allele_job("ovr-grp-wb-new", "Arntl<tm1Bra>", data_provider="MGI")
        transport_wb_allele = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_allele_prefetch_store()):
            res_wb_allele = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[allele_job_wb]],
                agent_runner=lambda req, *, binding: _terra_allele_result(req, "WB:ORDINARY_NEW_RULE"),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("WB",)),
            )
        assert len(transport_wb_allele.calls) == 0
        assert res_wb_allele.validator_agent_run_count == 1
        assert res_wb_allele.dedupe_group_results[0][0].resolved_values["allele_id"] == "WB:ORDINARY_NEW_RULE"

        # 2c. Active WB group on gene_validation (overridden bundled WB rule) -> bypassed!
        gene_job_wb = _make_gene_job("ovr-grp-gene-wb", "daf-16")
        transport_wb_gene = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_gene_prefetch_store()):
            res_wb_gene = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[gene_job_wb]],
                agent_runner=lambda req, *, binding: _terra_gene_result(req, "WB:ORDINARY_GENE_GROUP_OVERRIDE"),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("WB",)),
            )
        assert len(transport_wb_gene.calls) == 0
        assert res_wb_gene.validator_agent_run_count == 1
        assert (
            res_wb_gene.dedupe_group_results[0][0].resolved_values["gene_id"]
            == "WB:ORDINARY_GENE_GROUP_OVERRIDE"
        )

        # 2d. Active RGD group on allele_validation (NOT overridden; canonical bundled RGD rule) -> fast-path runs!
        allele_job_rgd = _make_allele_job("ovr-grp-rgd-ok", "Arntl<tm1Bra>", data_provider="MGI")
        transport_rgd = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_allele_prefetch_store()):
            res_rgd = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[allele_job_rgd]],
                agent_runner=lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("Ordinary validator must not run when only inactive groups are overridden")
                ),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("RGD",)),
            )
        assert res_rgd.validator_agent_run_count == 0
        assert res_rgd.dedupe_group_results[0][0].resolved_values["allele_id"] == "MGI:3718499"
        assert len(transport_rgd.calls) > 0
    finally:
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


@pytest.mark.usefixtures("expect_no_runtime_reports")
def test_unproven_or_mismatched_prompt_provenance_fails_closed(monkeypatch, tmp_path):
    """Unproven bundle provenance, missing cache templates, and stale/mismatched cache entries fail closed."""
    import src.lib.agent_studio.catalog_service as cat_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        clean_config = tmp_path / "clean_unproven_config"
        clean_config.mkdir()
        _load_real_bundles_and_prompt_cache(monkeypatch, clean_config)

        fake_allele_agent = SimpleNamespace(
            agent_key="allele_validation",
            visibility="system",
            group_prompt_overrides={},
            group_rules_enabled=True,
            tool_ids=["agr_curation_query"],
            group_tool_policy={},
        )
        monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda _k, _kw: fake_allele_agent)

        # 1. Missing active system template in prompt cache -> fail closed.
        monkeypatch.setattr(prompt_cache, "get_prompt_optional", lambda *_a, **_kw: None)
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("MGI",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "system_prompt_template_missing")

        # 2. Cached system prompt source_file disagrees with canonical bundle -> fail closed.
        monkeypatch.setattr(
            prompt_cache,
            "get_prompt_optional",
            lambda _agent, prompt_type="system", group_id=None: SimpleNamespace(
                source_file="config/agents/allele/prompt.yaml"
                if prompt_type == "system"
                else "packages/agr.alliance/agents/allele/group_rules/mgi.yaml"
            ),
        )
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("MGI",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "prompt_provenance_mismatch")

        canonical_sys = prompt_cache._active_cache["allele_validation:system:base"]
        canonical_mgi = prompt_cache._active_cache["allele_validation:group_rules:MGI"]

        # 3. Cached group rule source_file disagrees with canonical bundle -> fail closed.
        monkeypatch.setattr(
            prompt_cache,
            "get_prompt_optional",
            lambda _agent, prompt_type="system", group_id=None: SimpleNamespace(
                source_file="packages/agr.alliance/agents/allele/prompt.yaml"
                if prompt_type == "system"
                else "config/agents/allele/group_rules/mgi.yaml",
                content=canonical_sys.content
                if prompt_type == "system"
                else canonical_mgi.content,
            ),
        )
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("MGI",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "group_rule_provenance_mismatch")

        # 4. Active DB group rule for unbundled group WB -> fail closed.
        monkeypatch.setattr(
            prompt_cache,
            "get_prompt_optional",
            lambda _agent, prompt_type="system", group_id=None: (
                SimpleNamespace(
                    source_file="packages/agr.alliance/agents/allele/prompt.yaml",
                    content=canonical_sys.content,
                )
                if prompt_type == "system"
                else SimpleNamespace(
                    source_file="config/agents/allele/group_rules/wb.yaml",
                    content="Unbundled WB allele rules.",
                )
                if group_id == "WB"
                else None
            ),
        )
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("WB",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "group_rule_provenance_mismatch")

        # 5. Canonical source_file with divergent cached content (e.g. reactivated historical DB row) -> fail closed.
        monkeypatch.setattr(
            prompt_cache,
            "get_prompt_optional",
            lambda _agent, prompt_type="system", group_id=None: (
                SimpleNamespace(
                    source_file=canonical_sys.source_file,
                    content="Historical reactivated allele base prompt text.",
                )
                if prompt_type == "system"
                else SimpleNamespace(
                    source_file=canonical_mgi.source_file,
                    content=canonical_mgi.content,
                )
            ),
        )
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("MGI",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "prompt_provenance_mismatch")

        monkeypatch.setattr(
            prompt_cache,
            "get_prompt_optional",
            lambda _agent, prompt_type="system", group_id=None: (
                SimpleNamespace(
                    source_file=canonical_sys.source_file,
                    content=canonical_sys.content,
                )
                if prompt_type == "system"
                else SimpleNamespace(
                    source_file=canonical_mgi.source_file,
                    content="Historical reactivated MGI allele group rule text.",
                )
            ),
        )
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("MGI",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "group_rule_provenance_mismatch")

        # 6. Missing AgentDefinition (unproven bundle provenance) -> fail closed.
        monkeypatch.setattr(cat_mod, "_resolve_system_agent_definition", lambda _k: None)
        auth, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "allele_validation",
            authenticated_groups=("MGI",),
        )
        assert (auth, tools, reason) == (False, frozenset(), "agent_provenance_unavailable")
    finally:
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


def test_prompt_loader_refreshes_legacy_source_file_on_unchanged_prompt_keeping_fast_path_authorized(
    monkeypatch, tmp_path
):
    """Upgraded DB rows with legacy config/agents/... source_file refresh in place on unchanged content."""
    from pathlib import Path
    import yaml

    import src.lib.agent_studio.catalog_service as cat_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache
    from src.models.sql.prompts import PromptTemplate

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        repo_root = Path(__file__).resolve().parents[5]
        packages_dir = repo_root / "packages"
        clean_config = tmp_path / "clean_legacy_refresh_config"
        clean_config.mkdir()
        monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(packages_dir))
        monkeypatch.setenv("AGR_RUNTIME_CONFIG_DIR", str(clean_config))

        wb_yaml_content = yaml.safe_load(
            (packages_dir / "alliance" / "agents" / "gene" / "group_rules" / "wb.yaml").read_text(
                encoding="utf-8"
            )
        )["content"]

        session = _InMemoryPromptSession()
        seeded_legacy_row = PromptTemplate(
            agent_name="gene_validation",
            prompt_type="group_rules",
            group_id="WB",
            content=wb_yaml_content,
            version=1,
            is_active=True,
            source_file="config/agents/gene/group_rules/wb.yaml",
        )
        session.add(seeded_legacy_row)

        agent_loader.load_agent_definitions(force_reload=True)
        prompt_loader.load_prompts(db=session, force_reload=True)
        prompt_cache.initialize(session)

        # In-place refresh without bumping version or adding a duplicate active row.
        assert seeded_legacy_row.version == 1
        assert (
            seeded_legacy_row.source_file
            == "packages/agr.alliance/agents/gene/group_rules/wb.yaml"
        )
        wb_rows = [
            row
            for row in session.rows
            if row.agent_name == "gene_validation"
            and row.prompt_type == "group_rules"
            and row.group_id == "WB"
        ]
        assert len(wb_rows) == 1

        fake_gene_agent = SimpleNamespace(
            agent_key="gene_validation",
            visibility="system",
            group_prompt_overrides={},
            group_rules_enabled=True,
            tool_ids=["agr_curation_query"],
            group_tool_policy={},
        )
        monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda _k, _kw: fake_gene_agent)

        authorized, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "gene_validation",
            authenticated_groups=("WB",),
            supported_prompt_source_file="packages/agr.alliance/agents/gene/prompt.yaml",
            supported_group_rule_source_files={
                "WB": "packages/agr.alliance/agents/gene/group_rules/wb.yaml",
            },
        )
        assert authorized is True
        assert reason is None
        assert tools == frozenset({"agr_curation_query"})
    finally:
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


def test_agent_config_source_symlink_containment_and_resolved_provenance(tmp_path):
    """Symlinks outside package, override symlinks into package, in-package redirects, and symlinked package roots."""
    from src.lib.config.agent_sources import AgentConfigSource, GroupRuleSource

    real_pkg = tmp_path / "real_packages" / "demo"
    gene_dir = real_pkg / "agents" / "gene"
    gene_rules = gene_dir / "group_rules"
    extractor_rules = real_pkg / "agents" / "gene_extractor" / "group_rules"
    gene_rules.mkdir(parents=True)
    extractor_rules.mkdir(parents=True)

    external_dir = tmp_path / "external"
    external_dir.mkdir()
    external_prompt = external_dir / "prompt.yaml"
    external_prompt.write_text("content: External prompt\n", encoding="utf-8")

    real_prompt = gene_dir / "prompt.yaml"
    real_prompt.write_text("content: Canonical package prompt\n", encoding="utf-8")
    extractor_wb = extractor_rules / "wb.yaml"
    extractor_wb.write_text("group_id: WB\ncontent: Extractor WB rules\n", encoding="utf-8")

    # (a) Symlink inside package pointing outside package -> package_id is None.
    escaped_prompt = gene_dir / "escaped_prompt.yaml"
    escaped_prompt.symlink_to(external_prompt)
    src_escaped = AgentConfigSource(
        folder_name="gene",
        agent_dir=gene_dir,
        agent_yaml=None,
        prompt_yaml=escaped_prompt,
        schema_py=None,
        package_id="demo.pkg",
        package_path=real_pkg,
    )
    prov_escaped = src_escaped.prompt_provenance()
    assert prov_escaped is not None
    assert prov_escaped.package_id is None
    assert not prov_escaped.source_file.startswith("packages/demo.pkg/")

    # (b) Override-dir symlink pointing into package -> package_id is None.
    override_dir = tmp_path / "runtime_config" / "agents" / "gene"
    override_dir.mkdir(parents=True)
    override_symlink = override_dir / "prompt.yaml"
    override_symlink.symlink_to(real_prompt)
    src_override_link = AgentConfigSource(
        folder_name="gene",
        agent_dir=override_dir,
        agent_yaml=None,
        prompt_yaml=override_symlink,
        schema_py=None,
        package_id="demo.pkg",
        package_path=real_pkg,
    )
    prov_override_link = src_override_link.prompt_provenance()
    assert prov_override_link is not None
    assert prov_override_link.package_id is None
    assert not prov_override_link.source_file.startswith("packages/demo.pkg/")

    # (c) In-package symlink redirecting to another file -> resolved relative path mismatches gene rule path.
    redirected_wb = gene_rules / "wb.yaml"
    redirected_wb.symlink_to(extractor_wb)
    src_redirect = AgentConfigSource(
        folder_name="gene",
        agent_dir=gene_dir,
        agent_yaml=None,
        prompt_yaml=real_prompt,
        schema_py=None,
        group_rule_files=(redirected_wb,),
        package_id="demo.pkg",
        package_path=real_pkg,
        group_rule_sources=(
            GroupRuleSource(path=redirected_wb, package_id="demo.pkg", package_path=real_pkg),
        ),
    )
    wb_prov = src_redirect.group_rule_provenances()["WB"]
    assert wb_prov.source_file == "packages/demo.pkg/agents/gene_extractor/group_rules/wb.yaml"
    assert wb_prov.source_file != "packages/demo.pkg/agents/gene/group_rules/wb.yaml"

    # (d) Symlinked package root with genuine internal file -> owned by package_id.
    symlinked_pkg = tmp_path / "symlink_packages" / "demo"
    symlinked_pkg.parent.mkdir(parents=True)
    symlinked_pkg.symlink_to(real_pkg)
    linked_prompt = symlinked_pkg / "agents" / "gene" / "prompt.yaml"
    src_symlink_root = AgentConfigSource(
        folder_name="gene",
        agent_dir=symlinked_pkg / "agents" / "gene",
        agent_yaml=None,
        prompt_yaml=linked_prompt,
        schema_py=None,
        package_id="demo.pkg",
        package_path=symlinked_pkg,
    )
    prov_symlink_root = src_symlink_root.prompt_provenance()
    assert prov_symlink_root is not None
    assert prov_symlink_root.package_id == "demo.pkg"
    assert prov_symlink_root.source_file == "packages/demo.pkg/agents/gene/prompt.yaml"
    assert prov_symlink_root.content_hash is not None


def test_ordinary_validator_receives_active_groups_and_assembles_file_backed_group_override(
    monkeypatch, tmp_path
):
    """When fast-path bypasses a file-backed group override, ordinary validator receives active_groups and override text."""
    import src.lib.agent_studio.catalog_service as cat_mod
    import src.lib.domain_packs.validator_dispatch as dispatch_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        override_marker_allele = "UNIQUE_DEPLOYMENT_ALLELE_MGI_OVERRIDE_4242"
        override_marker_gene = "UNIQUE_DEPLOYMENT_GENE_MGI_OVERRIDE_7373"
        override_config = tmp_path / "ordinary_group_override_config"
        allele_rules_dir = override_config / "agents" / "allele" / "group_rules"
        allele_rules_dir.mkdir(parents=True)
        (allele_rules_dir / "mgi.yaml").write_text(
            f"group_id: MGI\ncontent: |\n  {override_marker_allele}\n",
            encoding="utf-8",
        )
        gene_rules_dir = override_config / "agents" / "gene" / "group_rules"
        gene_rules_dir.mkdir(parents=True)
        (gene_rules_dir / "mgi.yaml").write_text(
            f"group_id: MGI\ncontent: |\n  {override_marker_gene}\n",
            encoding="utf-8",
        )
        _load_real_bundles_and_prompt_cache(monkeypatch, override_config)

        fake_db_agents = {
            "allele_validation": SimpleNamespace(
                agent_key="allele_validation",
                visibility="system",
                group_prompt_overrides={},
                group_rules_enabled=True,
                tool_ids=["agr_curation_query"],
                group_tool_policy={},
            ),
            "gene_validation": SimpleNamespace(
                agent_key="gene_validation",
                visibility="system",
                group_prompt_overrides={},
                group_rules_enabled=True,
                tool_ids=["agr_curation_query"],
                group_tool_policy={},
            ),
        }

        captured_build_kwargs: list[dict[str, Any]] = []
        captured_prompts: list[str] = []

        def _capture_build_agent(agent_key, **kwargs):
            captured_build_kwargs.append(dict(kwargs))
            prompt_bundle = cat_mod._build_runtime_instructions(
                db_agent=fake_db_agents[agent_key],
                runtime_kwargs=kwargs,
                canonical_tool_ids=["agr_curation_query"],
            )
            captured_prompts.append(prompt_bundle.render())
            raise RuntimeError("stop_after_prompt_capture")

        monkeypatch.setattr(
            dispatch_mod, "_build_available_validator_agent", _capture_build_agent
        )

        allele_job = _make_allele_job("ord-grp-1", "Arntl<tm1Bra>", data_provider="MGI")
        gene_job = _make_gene_job("ord-grp-batch-1", "Trp53", extra_inputs={"data_provider": "MGI"})
        runtime_ctx = ValidatorRuntimeContext(authenticated_groups=("MGI",))

        # Single ordinary validator path (allele_validation).
        with pytest.raises(RuntimeError, match="stop_after_prompt_capture"):
            dispatch_mod.run_package_scoped_validator_agent(
                allele_job.request,
                binding=allele_job.match.binding,
                runtime_context=runtime_ctx,
            )

        # Batch ordinary validator path (gene_validation supports domain_validator_batch).
        with pytest.raises(RuntimeError, match="stop_after_prompt_capture"):
            dispatch_mod.run_package_scoped_validator_agent_batch(
                [gene_job],
                binding=gene_job.match.binding,
                runtime_context=runtime_ctx,
            )

        assert len(captured_build_kwargs) == 2
        assert captured_build_kwargs[0]["authenticated_groups"] == ["MGI"]
        assert captured_build_kwargs[0]["active_groups"] == ["MGI"]
        assert override_marker_allele in captured_prompts[0]
        assert captured_build_kwargs[1]["authenticated_groups"] == ["MGI"]
        assert captured_build_kwargs[1]["active_groups"] == ["MGI"]
        assert override_marker_gene in captured_prompts[1]
    finally:
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


def test_allele_bundled_group_rules_reject_filename_group_id_mismatch_and_tolerate_malformed_inactive_yaml(
    monkeypatch, tmp_path
):
    """Mismatched filename vs group_id is rejected and malformed inactive YAML never breaks valid active groups."""
    import agr_ai_curation_alliance.compact_contracts as cc

    fake_pkg_root = tmp_path / "alliance_pkg"
    allele_rules = fake_pkg_root / "agents" / "allele" / "group_rules"
    allele_rules.mkdir(parents=True)

    # Valid MGI rule
    (allele_rules / "mgi.yaml").write_text(
        "group_id: MGI\ncontent: Canonical MGI allele rules.\n",
        encoding="utf-8",
    )
    # Filename/group_id mismatch: wb.yaml claiming group_id: MGI
    (allele_rules / "wb.yaml").write_text(
        "group_id: MGI\ncontent: Spoofed MGI rules inside wb.yaml.\n",
        encoding="utf-8",
    )
    # Malformed inactive YAML
    (allele_rules / "fb.yaml").write_text(
        "group_id: [unterminated\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(cc, "_ALLIANCE_PACKAGE_ROOT", fake_pkg_root)
    monkeypatch.setattr(cc, "_ALLELE_GROUP_RULES_DIR", allele_rules)
    cc._load_bundled_group_rule_assets.cache_clear()
    cc._load_allele_group_rule_content.cache_clear()
    try:
        supported = cc._bundled_group_rule_source_files("allele")
        assert dict(supported) == {
            "MGI": "packages/agr.alliance/agents/allele/group_rules/mgi.yaml"
        }
        assert cc._load_allele_group_rule_content("MGI") == "Canonical MGI allele rules."
        assert cc._load_allele_group_rule_content("WB") is None
        assert cc._load_allele_group_rule_content("FB") is None
    finally:
        cc._load_bundled_group_rule_assets.cache_clear()
        cc._load_allele_group_rule_content.cache_clear()


def test_compact_contracts_rejects_in_package_rule_symlink_redirect_and_supports_symlinked_root(
    monkeypatch, tmp_path
):
    """In-package symlink from gene/group_rules/wb.yaml -> gene_extractor/group_rules/wb.yaml is denied; symlinked root still works."""
    import agr_ai_curation_alliance.compact_contracts as cc

    real_pkg = tmp_path / "real_alliance_pkg"
    gene_rules = real_pkg / "agents" / "gene" / "group_rules"
    extractor_rules = real_pkg / "agents" / "gene_extractor" / "group_rules"
    gene_rules.mkdir(parents=True)
    extractor_rules.mkdir(parents=True)

    (gene_rules / "mgi.yaml").write_text(
        "group_id: MGI\ncontent: Canonical gene MGI rules.\n",
        encoding="utf-8",
    )
    extractor_wb = extractor_rules / "wb.yaml"
    extractor_wb.write_text(
        "group_id: WB\ncontent: Extractor WB rules.\n",
        encoding="utf-8",
    )
    (gene_rules / "wb.yaml").symlink_to(extractor_wb)

    # Also test via a symlinked package root.
    symlinked_pkg = tmp_path / "symlink_alliance_pkg"
    symlinked_pkg.symlink_to(real_pkg)

    monkeypatch.setattr(cc, "_ALLIANCE_PACKAGE_ROOT", symlinked_pkg)
    cc._load_bundled_group_rule_assets.cache_clear()
    try:
        sources, hashes = cc._bundled_group_rule_provenance("gene")
        assert dict(sources) == {
            "MGI": "packages/agr.alliance/agents/gene/group_rules/mgi.yaml"
        }
        assert set(hashes) == {"MGI"}
        assert "WB" not in sources
        assert "WB" not in hashes
    finally:
        cc._load_bundled_group_rule_assets.cache_clear()


def test_rubric_disk_content_drift_after_cache_init_fails_closed(monkeypatch, tmp_path):
    """If bundled allele rule content on disk changes after cache init, rubric content hash mismatch bypasses fast-path."""
    import agr_ai_curation_alliance.compact_contracts as cc
    import src.lib.agent_studio.catalog_service as cat_mod
    import src.lib.domain_packs.validation_prefetch as vp_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        _capture_trace_events(monkeypatch)
        monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", "enforce")
        monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
        monkeypatch.setattr(vp_mod, "_default_tool_policy_checker", lambda _tools: None)

        clean_config = tmp_path / "clean_drift_config"
        clean_config.mkdir()
        _load_real_bundles_and_prompt_cache(monkeypatch, clean_config)

        fake_allele_agent = SimpleNamespace(
            agent_key="allele_validation",
            visibility="system",
            group_prompt_overrides={},
            group_rules_enabled=True,
            tool_ids=["agr_curation_query"],
            group_tool_policy={},
        )
        monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda _k, _kw: fake_allele_agent)

        # Simulate disk YAML changing after agent_loader + prompt_cache were initialized:
        # point compact_contracts at a mutated copy of the package containing modified allele/mgi.yaml.
        mutated_pkg = tmp_path / "mutated_alliance"
        allele_dir = mutated_pkg / "agents" / "allele"
        allele_rules_dir = allele_dir / "group_rules"
        allele_rules_dir.mkdir(parents=True)
        canonical_sys = prompt_cache._active_cache["allele_validation:system:base"]
        (allele_dir / "prompt.yaml").write_text(
            f"agent_id: allele_validation\nsystem_agent_key: allele_validation\ncontent: {json.dumps(canonical_sys.content)}\n",
            encoding="utf-8",
        )
        (allele_rules_dir / "mgi.yaml").write_text(
            "group_id: MGI\ncontent: Mutated MGI allele rules written to disk after startup.\n",
            encoding="utf-8",
        )

        monkeypatch.setattr(cc, "_ALLIANCE_PACKAGE_ROOT", mutated_pkg)
        monkeypatch.setattr(cc, "_ALLELE_GROUP_RULES_DIR", allele_rules_dir)
        cc._load_bundled_prompt_asset.cache_clear()
        cc._load_bundled_group_rule_assets.cache_clear()
        cc._load_allele_group_rule_content.cache_clear()

        transport = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        allele_job = _make_allele_job("disk-drift-1", "Arntl<tm1Bra>", data_provider="MGI")
        with active_prefetch_store(_seed_allele_prefetch_store()):
            res = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[allele_job]],
                agent_runner=lambda req, *, binding: _terra_allele_result(req, "MGI:ORDINARY_DISK_DRIFT"),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=("MGI",)),
            )
        assert len(transport.calls) == 0
        assert res.validator_agent_run_count == 1
        assert res.dedupe_group_results[0][0].resolved_values["allele_id"] == "MGI:ORDINARY_DISK_DRIFT"
    finally:
        cc._load_bundled_prompt_asset.cache_clear()
        cc._load_bundled_group_rule_assets.cache_clear()
        cc._load_allele_group_rule_content.cache_clear()
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


def test_admin_custom_prompt_with_identical_content_is_not_promoted_to_file_backed_provenance(
    monkeypatch, tmp_path
):
    """An admin-created DB prompt (source_file=None) with identical bundled content stays custom and denied."""
    from pathlib import Path
    import yaml

    import src.lib.agent_studio.catalog_service as cat_mod
    from src.lib.config import agent_loader, prompt_loader
    from src.lib.prompts import cache as prompt_cache
    from src.models.sql.prompts import PromptTemplate

    saved_active = dict(prompt_cache._active_cache)
    saved_version = dict(prompt_cache._version_cache)
    saved_initialized = prompt_cache._initialized
    try:
        repo_root = Path(__file__).resolve().parents[5]
        packages_dir = repo_root / "packages"
        clean_config = tmp_path / "clean_admin_custom_config"
        clean_config.mkdir()
        monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(packages_dir))
        monkeypatch.setenv("AGR_RUNTIME_CONFIG_DIR", str(clean_config))

        canonical_gene_content = yaml.safe_load(
            (packages_dir / "alliance" / "agents" / "gene" / "prompt.yaml").read_text(
                encoding="utf-8"
            )
        )["content"]

        session = _InMemoryPromptSession()
        admin_custom_row = PromptTemplate(
            agent_name="gene_validation",
            prompt_type="system",
            group_id=None,
            content=canonical_gene_content,
            version=2,
            is_active=True,
            source_file=None,
        )
        session.add(admin_custom_row)

        agent_loader.load_agent_definitions(force_reload=True)
        prompt_loader.load_prompts(db=session, force_reload=True)
        prompt_cache.initialize(session)

        # Admin custom row must NOT have source_file promoted!
        assert admin_custom_row.source_file is None
        assert admin_custom_row.version == 2

        fake_gene_agent = SimpleNamespace(
            agent_key="gene_validation",
            visibility="system",
            group_prompt_overrides={},
            group_rules_enabled=True,
            tool_ids=["agr_curation_query"],
            group_tool_policy={},
        )
        monkeypatch.setattr(cat_mod, "_get_db_agent_row", lambda _k, _kw: fake_gene_agent)

        authorized, tools, reason = cat_mod.resolve_system_validator_fast_path_authorization(
            "gene_validation",
            authenticated_groups=("WB",),
        )
        assert (authorized, tools, reason) == (
            False,
            frozenset(),
            "custom_prompt_template_active",
        )
    finally:
        prompt_cache._active_cache = saved_active
        prompt_cache._version_cache = saved_version
        prompt_cache._initialized = saved_initialized
        agent_loader.reset_cache()
        prompt_loader.reset_cache()


@pytest.mark.parametrize("mode", ["off", "enforce"])
def test_missing_allele_rules_dir_marks_screening_ineligible_without_crashing_ordinary_validation(
    monkeypatch, tmp_path, mode
):
    """Missing allele rules dir must make fast-path ineligible without crashing ordinary validation."""
    import agr_ai_curation_alliance.compact_contracts as cc

    _capture_trace_events(monkeypatch)
    _allow_all_tool_policies(monkeypatch)
    monkeypatch.setenv("VALIDATION_FAST_PATH_MODE", mode)
    monkeypatch.setenv("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "false")
    monkeypatch.setattr(cc, "_ALLELE_GROUP_RULES_DIR", tmp_path / "missing_allele_rules")
    cc._load_bundled_group_rule_assets.cache_clear()
    cc._load_allele_group_rule_content.cache_clear()
    try:
        allele_schema = get_agent_schema("AlleleResultEnvelope")
        job = _make_allele_job("missing-dir-1", "Arntl<tm1Bra>", data_provider="MGI")

        # Direct compact runtime construction (used by ordinary validation too) succeeds cleanly
        # with fast_path_rubric=None even when authenticated_groups is empty.
        rt = runtime_for_schema(
            [job.request],
            result_schema=allele_schema,
            authenticated_groups=(),
        )
        assert rt is not None
        assert rt.contracts["missing-dir-1"].fast_path_rubric is None

        # Dispatch with empty groups and both mode=off / mode=enforce routes to ordinary validator
        # with zero screening calls.
        transport = _patch_transport(
            monkeypatch, _FakeDecisionsTransport(_clear_winner_responder())
        )
        with active_prefetch_store(_seed_allele_prefetch_store()):
            res = _execute_validator_run_group_uncaptured(
                _ValidatorRunGroup(dedupe_group_indexes=(0,)),
                grouped_jobs=[[job]],
                agent_runner=lambda req, *, binding: _terra_allele_result(
                    req, f"MGI:ORDINARY_{mode.upper()}"
                ),
                batch_runner=lambda *_a, **_kw: [],
                event_emitter=None,
                runtime_context=ValidatorRuntimeContext(authenticated_groups=()),
            )
        assert len(transport.calls) == 0
        assert res.validator_agent_run_count == 1
        assert (
            res.dedupe_group_results[0][0].resolved_values["allele_id"]
            == f"MGI:ORDINARY_{mode.upper()}"
        )
    finally:
        cc._load_bundled_group_rule_assets.cache_clear()
        cc._load_allele_group_rule_content.cache_clear()
