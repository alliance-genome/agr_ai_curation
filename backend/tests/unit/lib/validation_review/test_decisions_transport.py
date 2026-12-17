"""Unit tests for swappable OpenAI / direct Google Gemini Decisions transport."""

from __future__ import annotations

import asyncio
import copy
from decimal import Decimal
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import AsyncOpenAI

from src.lib.openai_agents import config as agents_config
from src.lib.openai_agents.paper_run_budget import (
    PaperRunBudget,
    PaperRunBudgetExceededError,
    paper_run_budget_scope,
)
from src.lib.validation_history.store import HistoryScope
from src.lib.validation_review import quick_check
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.decisions_transport import (
    GEMINI_DECISIONS_URL,
    GEMINI_PROVIDER,
    OPENAI_PROVIDER,
    GeminiDecisionsTransport,
    OpenAIDecisionsTransport,
    QuickCheckProviderError,
    QuickCheckResponseError,
    QuickCheckUnavailable,
    actor_id_for_model,
    build_decisions_transport,
    encode_gemini_questions,
    normalize_gemini_answers,
    normalize_gemini_usage,
    resolve_quick_check_provider_model,
)

SCOPE = HistoryScope("owner-1", "11111111-1111-1111-1111-111111111111", "session-1")
QUESTION = "Extract Drosophila genes studied experimentally in this paper."


def _gemini_answers(questions: dict[str, dict], *, overrides: dict[str, dict] | None = None) -> dict[str, dict]:
    overrides = overrides or {}
    out: dict[str, dict] = {}
    for name, spec in questions.items():
        if name in overrides:
            out[name] = overrides[name]
            continue
        if spec["type"] == "choice":
            out[name] = {
                "type": "choice",
                "choice": "accept",
                "confidence": 0.92,
                "probabilities": {"accept": 0.92, "remove_out_of_scope": 0.03, "needs_review": 0.05},
            }
        else:
            p_yes = 0.03 if name.startswith(("sup_neg__", "own_neg__")) else 0.96
            out[name] = {
                "type": "noul",
                "noul": p_yes,
                "confidence": max(p_yes, 1.0 - p_yes),
            }
    return out


def _openai_answers(questions: list[dict]) -> list[dict]:
    out = []
    for q in questions:
        if q["type"] == "choice":
            out.append({
                "type": "choice",
                "name": q["name"],
                "probabilities": [
                    {"value": "accept", "probability": 0.92},
                    {"value": "remove_out_of_scope", "probability": 0.03},
                    {"value": "needs_review", "probability": 0.05},
                ],
            })
        else:
            p = 0.03 if q["name"].startswith(("sup_neg__", "own_neg__")) else 0.96
            out.append({"type": "predicate", "name": q["name"], "probability": p})
    return out


def _gemini_pricing_snapshot() -> dict:
    return {
        "schema_version": 1,
        "currency": "USD",
        "source": "unit-test",
        "captured_at": "2026-12-15T00:00:00Z",
        "providers": {
            "gemini": [
                {
                    "id": "gemini:gemini-decision-2",
                    "unit": "TOKENS",
                    "matchPattern": "^gemini-decision-2$",
                    "startDate": "2025-01-01T00:00:00Z",
                    "pricingTiers": [
                        {
                            "name": "standard",
                            "isDefault": True,
                            "prices": {
                                "input": Decimal("0.0000001"),
                                "output": Decimal("0"),
                                "input_cached_tokens": Decimal("0.00000001"),
                                "input_cache_creation": Decimal("0"),
                            },
                        }
                    ],
                }
            ]
        },
    }


def _single_record_packet(*, record_count: int = 1, include_validator: bool = True) -> dict:
    records = []
    evidence = {}
    handles = {}
    for i in range(1, record_count + 1):
        eh = f"E{i}"
        evidence[eh] = {"verified_quote": f"Experimental gene G{i} quote.", "page": 1, "section": "Results"}
        review_items = [{"review": "record", "handle": f"D{i}"}]
        handles[f"D{i}"] = {"expected_version": 0, "decision_unit_id": f"u-rec-{i}"}
        if include_validator:
            review_items.append({
                "review": "validator_answer",
                "handle": f"V{i}",
                "validator": "gene_symbol",
                "field": "gene",
                "status": "validated",
                "values": {"symbol": f"G{i}"},
            })
            handles[f"V{i}"] = {"expected_version": 0, "decision_unit_id": f"u-val-{i}"}
        records.append({
            "record": f"R{i}",
            "target_id": f"target-{i}",
            "type": "gene_annotation",
            "role": "primary",
            "values": {"gene": f"G{i}"},
            "evidence": [eh],
            "review": review_items,
        })
    return {"records": records, "evidence": evidence, "handles": handles}


def _source():
    return SimpleNamespace(metadata={"execution_context": {"source_kind": "chat"}})


def test_resolve_provider_model_defaults_case_insensitivity_and_validation(monkeypatch):
    monkeypatch.delenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", raising=False)
    assert resolve_quick_check_provider_model() == (OPENAI_PROVIDER, "gpt-6-luna")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", " GeMiNi ")
    assert resolve_quick_check_provider_model() == (GEMINI_PROVIDER, "gemini-decision-2")
    assert resolve_quick_check_provider_model(" OpEnAi ") == (OPENAI_PROVIDER, "gpt-6-luna")
    assert actor_id_for_model("gemini-decision-2") == "validation_review.quick_check:gemini-decision-2"

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "openrouter")
    with pytest.raises(ValueError, match="VALIDATION_REVIEW_QUICK_CHECK_PROVIDER"):
        resolve_quick_check_provider_model()


def test_encode_gemini_questions_preserves_wording_and_choice_criteria():
    packet = _single_record_packet(record_count=1, include_validator=True)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    raw_questions = [q for q, *_ in prepared.calls[0].asked]

    encoded = encode_gemini_questions(raw_questions)
    assert set(encoded) == {q["name"] for q in raw_questions}
    assert encoded["scope_lenient__R1"]["type"] == "noul"
    assert encoded["scope_lenient__R1"]["instructions"] == raw_questions[0]["instructions"]
    assert encoded["val_entity__R1V1"]["type"] == "noul"
    choice = encoded["choice3__R1"]
    assert choice["type"] == "choice"
    assert set(choice["criteria"]) == {"accept", "remove_out_of_scope", "needs_review"}
    assert all(choice["criteria"].values())


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "match:R1",
        "risk:unexplained_clue",
        "has space",
        "bad.dot",
        "x" * 65,
    ],
)
def test_encode_gemini_questions_rejects_invalid_question_ids(bad_name: str):
    with pytest.raises(ValueError, match="Invalid Gemini Decisions question ID"):
        encode_gemini_questions(
            [{"name": bad_name, "type": "predicate", "instructions": "Check item."}]
        )


def test_encode_gemini_questions_accepts_max_length_and_underscore_ids():
    valid_names = ["match__R1", "risk__provider_taxon_conflict", "a" * 64, "Q-1_ok"]
    encoded = encode_gemini_questions(
        [{"name": name, "type": "predicate", "instructions": "Check."} for name in valid_names]
    )
    assert set(encoded) == set(valid_names)


def test_extract_safe_error_code_recognizes_invalid_request():
    from src.lib.validation_review.decisions_transport import _extract_safe_error_code

    resp = httpx.Response(
        400,
        json={"error": {"message": "bad question id", "code": "invalid_request"}},
    )
    assert _extract_safe_error_code(resp) == "INVALID_REQUEST"


@pytest.mark.asyncio
async def test_gemini_noul_reads_yes_probability_never_confidence():
    """P0 regression: noul=0.03 with confidence=0.97 must yield raw 0.03 and oriented negated 0.97."""
    sent_requests: list[tuple[str, dict, dict]] = []
    req_counter = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal req_counter
        req_counter += 1
        body = json.loads(request.content)
        sent_requests.append((str(request.url), dict(request.headers), body))
        answers = _gemini_answers(
            body["questions"],
            overrides={
                "sup_neg__R1": {"type": "noul", "noul": 0.03, "confidence": 0.97},
                "own_neg__R1": {"type": "noul", "noul": 0.04, "confidence": 0.96},
                "scope_lenient__R1": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            },
        )
        return httpx.Response(
            200,
            headers={"x-goog-request-id": f"goog-req-{req_counter}"},
            json={
                "answers": answers,
                "usage": {
                    "total_input_tokens": 1234,
                    "total_output_tokens": 0,
                    "total_cached_tokens": 200,
                },
            },
        )

    packet = _single_record_packet(record_count=1, include_validator=True)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-gemini-secret",
        max_retries=0,
    )
    async with transport:
        outcomes = await quick_check.run_check(prepared, transport, cache_key="pkt-1")

    summary = quick_check.summarize(prepared, outcomes)
    assert summary["status"] == "completed"
    assert len(sent_requests) == 2
    for url, headers, body in sent_requests:
        assert url == GEMINI_DECISIONS_URL
        assert headers["x-goog-api-key"] == "test-gemini-secret"
        assert body["model"] == "gemini-decision-2"
        assert "prompt_cache_key" not in body
        assert isinstance(body["questions"], dict)

    row = summary["records"][0]
    assert row["forward"]["sup_neg"] == pytest.approx(0.03)
    assert row["reversed"]["sup_neg"] == pytest.approx(0.03)
    assert row["average"]["sup_neg"] == pytest.approx(0.97)
    assert row["average"]["own_neg"] == pytest.approx(0.96)
    assert row["average"]["scope_lenient"] == pytest.approx(0.95)
    assert row["average"]["choice3:accept"] == pytest.approx(0.92)
    assert row["routes"]["strict"] == "skip"
    assert summary["usage"] == {"input": 2468, "cached_input": 400, "cache_write_input": 0, "output": 0}


@pytest.mark.asyncio
async def test_gemini_low_scope_noul_with_high_confidence_does_not_skip():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        answers = _gemini_answers(
            body["questions"],
            overrides={"scope_lenient__R1": {"type": "noul", "noul": 0.03, "confidence": 0.97}},
        )
        return httpx.Response(
            200, json={"answers": answers, "usage": {"total_input_tokens": 500, "total_output_tokens": 0}}
        )

    packet = _single_record_packet(record_count=1, include_validator=False)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-gemini-secret",
        max_retries=0,
    )
    async with transport:
        outcomes = await quick_check.run_check(prepared, transport, cache_key="pkt-2")
    summary = quick_check.summarize(prepared, outcomes)
    assert summary["records"][0]["average"]["scope_lenient"] == pytest.approx(0.03)
    assert summary["records"][0]["routes"]["strict"] == "remove"


@pytest.mark.asyncio
async def test_gemini_refusal_answer_leaves_record_with_supervisor():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        answers = _gemini_answers(
            body["questions"],
            overrides={"scope_lenient__R1": {"type": "refusal"}},
        )
        return httpx.Response(
            200, json={"answers": answers, "usage": {"total_input_tokens": 400, "total_output_tokens": 0}}
        )

    packet = _single_record_packet(record_count=1, include_validator=False)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-key",
        max_retries=0,
    )
    async with transport:
        outcomes = await quick_check.run_check(prepared, transport, cache_key="pkt-refusal")
    summary = quick_check.summarize(prepared, outcomes)
    assert summary["status"] == "partial"
    assert len(summary["refused"]) == 2
    assert summary["records"][0]["routes"]["strict"] == "sol"


@pytest.mark.asyncio
async def test_gemini_duplicate_json_key_rejected_while_preserving_budget_and_trace_usage():
    raw_dup_body = (
        b'{"answers":{"scope_lenient__R1":{"type":"noul","noul":0.01,"confidence":0.99},'
        b'"scope_lenient__R1":{"type":"noul","noul":0.99,"confidence":0.99}},'
        b'"usage":{"total_input_tokens":100,"total_output_tokens":0}}'
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw_dup_body, headers={"Content-Type": "application/json"})

    packet = _single_record_packet(record_count=1, include_validator=False)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    budget = PaperRunBudget(
        max_wall_seconds=None,
        max_cost_usd=1.0,
        run_kind="flow",
        pricing_snapshot=_gemini_pricing_snapshot(),
    )
    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-key",
        max_retries=0,
    )
    with paper_run_budget_scope(budget):
        async with transport:
            outcomes = await quick_check.run_check(prepared, transport, cache_key="pkt-dup")

    summary = quick_check.summarize(prepared, outcomes)
    assert summary["status"] == "failed"
    assert summary["error"] == {"type": "QuickCheckResponseError"}
    assert summary["usage"] == {"input": 200, "cached_input": 0, "cache_write_input": 0, "output": 0}
    assert budget.spent_usd > Decimal("0")


@pytest.mark.asyncio
async def test_cross_chunk_unsolicited_answer_and_undeclared_choice_are_rejected():
    """P0 regression: answers from wrong chunk or undeclared choice values must never authorize skip."""
    packet = _single_record_packet(record_count=101, include_validator=False)
    prepared = quick_check.prepare_check(packet, request=QUESTION)

    async def smuggle_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        answers = _gemini_answers(body["questions"])
        if len(body["questions"]) == 400:
            # Smuggle an unsolicited answer belonging to the second chunk.
            answers["scope_lenient__R101"] = {"type": "noul", "noul": 0.99, "confidence": 0.99}
        else:
            answers.pop("scope_lenient__R101", None)
        return httpx.Response(
            200, json={"answers": answers, "usage": {"total_input_tokens": 500, "total_output_tokens": 0}}
        )

    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(smuggle_handler)),
        api_key="test-key",
        max_retries=0,
    )
    async with transport:
        outcomes = await quick_check.run_check(prepared, transport, cache_key="pkt-smuggle")
    summary = quick_check.summarize(prepared, outcomes)
    assert summary["status"] == "failed"
    assert summary["routes"]["strict"]["skip"] == 0

    async def undeclared_choice_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        answers = _gemini_answers(body["questions"])
        answers["choice3__R1"]["probabilities"]["rogue_choice"] = 2.0
        return httpx.Response(
            200, json={"answers": answers, "usage": {"total_input_tokens": 200, "total_output_tokens": 0}}
        )

    small_prepared = quick_check.prepare_check(_single_record_packet(record_count=1, include_validator=False), request=QUESTION)
    transport2 = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(undeclared_choice_handler)),
        api_key="test-key",
        max_retries=0,
    )
    async with transport2:
        outcomes2 = await quick_check.run_check(small_prepared, transport2, cache_key="pkt-rogue")
    summary2 = quick_check.summarize(small_prepared, outcomes2)
    assert summary2["status"] == "failed"
    assert summary2["routes"]["strict"]["skip"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 429, 503])
async def test_gemini_retries_transient_http_errors_and_succeeds(status_code):
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                status_code,
                headers={"Retry-After": "0"},
                json={"error": {"status": "UNAVAILABLE", "message": "secret-provider-body"}},
            )
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"answers": _gemini_answers(body["questions"]), "usage": {"total_input_tokens": 120, "total_output_tokens": 0}},
        )

    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-key",
        max_retries=1,
        initial_delay=0.0,
        max_delay=1.0,
    )
    async with transport:
        result = await transport.ask(
            input_text="hi",
            questions=[{"type": "predicate", "name": "scope_lenient__R1", "instructions": "In scope?"}],
        )
    assert attempts == 2
    assert result.usage == {"input": 120, "cached_input": 0, "cache_write_input": 0, "output": 0}


@pytest.mark.asyncio
async def test_gemini_terminates_cleanly_when_retry_after_exceeds_max_delay():
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "60"}, json={"error": {"status": "RESOURCE_EXHAUSTED"}})

    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-key",
        max_retries=2,
        initial_delay=0.0,
        max_delay=8.0,
    )
    async with transport:
        with pytest.raises(QuickCheckProviderError) as exc_info:
            await transport.ask(
                input_text="hi",
                questions=[{"type": "predicate", "name": "scope_lenient__R1", "instructions": "In scope?"}],
            )
    assert attempts == 1
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "RESOURCE_EXHAUSTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 402, 403, 404, 409])
async def test_gemini_does_not_retry_non_retryable_errors_and_never_leaks_unlisted_codes(
    status_code, monkeypatch, caplog
):
    """P0 regression: arbitrary strings in error.status/error.code/code must never reach logs or traces."""
    attempts = 0
    secret_marker = "x-goog-api-key: AIzaFakeSecretMarker"

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code,
            json={
                "code": secret_marker,
                "error": {"status": secret_marker, "code": secret_marker, "message": secret_marker},
            },
        )

    from src.lib.validation_review import reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "gemini")
    packet = _single_record_packet(record_count=1, include_validator=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("pkt-sec", copy.deepcopy(packet), None))
    events = []
    monkeypatch.setattr(
        "src.lib.openai_agents.extraction_trace_events.write_extraction_trace_event",
        lambda **kw: events.append(kw),
    )
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", lambda *a, **kw: True)
    monkeypatch.setattr(
        quick_check,
        "_decisions_client",
        lambda provider=None: GeminiDecisionsTransport(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            api_key="AIzaFakeSecretMarker",
            max_retries=2,
            initial_delay=0.0,
            max_delay=0.0,
        ),
    )

    caplog.set_level(logging.WARNING, logger=quick_check.__name__)
    outcome = await quick_check.apply_strict_skip(
        ReviewContext(SCOPE, "episode-1", "reviewer"),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(),
        advance_work=AsyncMock(),
    )
    assert outcome is None
    # 2 concurrent orders × 1 attempt each (zero retries on non-retryable status codes including 409).
    assert attempts == 2
    [event] = events
    serialized = json.dumps(event, default=str) + "\n".join(
        json.dumps(getattr(rec, "quick_check", None), default=str) for rec in caplog.records
    )
    assert secret_marker not in serialized
    assert "AIzaFakeSecretMarker" not in serialized
    error_summary = event["output_summary"]["error"]
    assert error_summary["type"] == "QuickCheckProviderError"
    assert error_summary["status_code"] == status_code
    assert "code" not in error_summary
    assert isinstance(error_summary["input_chars"], int) and error_summary["input_chars"] > 0
    assert error_summary["question_count"] == 4


@pytest.mark.asyncio
async def test_gemini_max_retries_zero_makes_exactly_one_attempt_on_timeout():
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("timed out")

    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-key",
        max_retries=0,
        initial_delay=0.0,
    )
    async with transport:
        with pytest.raises(QuickCheckProviderError) as exc_info:
            await transport.ask(
                input_text="hi",
                questions=[{"type": "predicate", "name": "scope_lenient__R1", "instructions": "In scope?"}],
            )
    assert attempts == 1
    assert exc_info.value.code == "ReadTimeout"


def test_missing_gemini_key_and_disabled_provider_fail_cleanly(monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_DISABLED_PROVIDERS", raising=False)
    with pytest.raises(QuickCheckUnavailable, match="GEMINI_API_KEY"):
        build_decisions_transport()

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_DISABLED_PROVIDERS", "gemini")
    with pytest.raises(agents_config.ProviderDisabledError):
        build_decisions_transport()


@pytest.mark.asyncio
async def test_404_question_late_chunk_failure_preserves_first_chunk_usage_for_both_providers():
    # Single indivisible record with 400 resolved validators -> 404 questions in one batch,
    # exercising in-call chunks() splitting (400 + 4) and _partial_requests usage preservation.
    packet = _single_record_packet(record_count=1, include_validator=False)
    for idx in range(1, 401):
        packet["records"][0]["review"].append({
            "review": "validator_answer",
            "handle": f"V{idx}",
            "validator": "gene_symbol",
            "field": f"gene_{idx}",
            "status": "validated",
            "values": {"symbol": f"G{idx}"},
        })
        packet["handles"][f"V{idx}"] = {"expected_version": 0, "decision_unit_id": f"u-val-{idx}"}
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    assert len(prepared.calls) == 2
    assert len(prepared.calls[0].asked) == 404

    # 1) Gemini
    gem_sizes: list[int] = []

    async def gem_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        q_count = len(body["questions"])
        gem_sizes.append(q_count)
        if q_count == 4:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(
            200,
            json={"answers": _gemini_answers(body["questions"]), "usage": {"total_input_tokens": 5000, "total_output_tokens": 0}},
        )

    async with GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(gem_handler)),
        api_key="test-key",
        max_retries=0,
    ) as gem_transport:
        gem_summary = quick_check.summarize(prepared, await quick_check.run_check(prepared, gem_transport, cache_key="pkt-404-g"))
    assert sorted(gem_sizes) == [4, 4, 400, 400]
    assert gem_summary["status"] == "failed"
    assert gem_summary["usage"] == {"input": 10000, "cached_input": 0, "cache_write_input": 0, "output": 0}

    # 2) OpenAI
    oai_sizes: list[int] = []

    async def oai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        q_count = len(body["questions"])
        oai_sizes.append(q_count)
        if q_count == 4:
            return httpx.Response(503, json={"error": {"message": "down"}})
        return httpx.Response(
            200,
            json={"answers": _openai_answers(body["questions"]), "usage": {"input_tokens": 4000, "output_tokens": 0}},
        )

    async with OpenAIDecisionsTransport(
        AsyncOpenAI(
            api_key="test-key",
            base_url="https://decisions.test/v1",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(oai_handler)),
        )
    ) as oai_transport:
        oai_summary = quick_check.summarize(prepared, await quick_check.run_check(prepared, oai_transport, cache_key="pkt-404-o"))
    assert sorted(oai_sizes) == [4, 4, 400, 400]
    assert oai_summary["status"] == "failed"
    assert oai_summary["usage"] == {"input": 8000, "cached_input": 0, "cache_write_input": 0, "output": 0}


@pytest.mark.asyncio
async def test_repeated_generic_x_request_id_does_not_undercharge_gemini_budget(monkeypatch):
    """P1 regression: generic x-request-id must not deduplicate distinct Gemini requests."""
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "gemini")
    packet = _single_record_packet(record_count=1, include_validator=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-budget", copy.deepcopy(packet), None))
    record_spy = Mock(side_effect=AssertionError("must not commit auto-accepts after budget exhaustion"))
    monkeypatch.setattr(review_decisions, "record_packet_decisions", record_spy)

    req_n = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal req_n
        req_n += 1
        body = json.loads(request.content)
        # Repeated generic x-request-id across both orders, distinct x-goog-request-id.
        # 500_000 tokens at $0.10/1M = $0.05 each -> $0.10 total > $0.08 cap.
        return httpx.Response(
            200,
            headers={"x-request-id": "shared-proxy-corr-id", "x-goog-request-id": f"goog-unique-{req_n}"},
            json={
                "answers": _gemini_answers(body["questions"]),
                "usage": {"total_input_tokens": 500_000, "total_output_tokens": 0},
            },
        )

    monkeypatch.setattr(
        quick_check,
        "_decisions_client",
        lambda provider=None: GeminiDecisionsTransport(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            api_key="test-key",
            max_retries=0,
        ),
    )

    budget = PaperRunBudget(
        max_wall_seconds=None,
        max_cost_usd=0.08,
        run_kind="flow",
        pricing_snapshot=_gemini_pricing_snapshot(),
    )
    with paper_run_budget_scope(budget):
        with pytest.raises(PaperRunBudgetExceededError):
            await quick_check.apply_strict_skip(
                ReviewContext(SCOPE, "episode-1", "reviewer"),
                curator_request=QUESTION,
                record=_source(),
                checkpoint_provider=Mock(return_value="ckpt"),
                advance_work=AsyncMock(),
            )

    record_spy.assert_not_called()
    assert float(budget.spent_usd) == pytest.approx(0.10)


@pytest.mark.asyncio
async def test_budget_expiring_during_checkpoint_provider_blocks_persistence(monkeypatch):
    """P0 regression: wall-clock budget expiring during checkpoint_provider must prevent persistence."""
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "gemini")
    packet = _single_record_packet(record_count=1, include_validator=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-ckpt-exp", copy.deepcopy(packet), None))
    record_spy = Mock(side_effect=AssertionError("must not persist after wall-clock expiry in checkpoint_provider"))
    monkeypatch.setattr(review_decisions, "record_packet_decisions", record_spy)

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"answers": _gemini_answers(body["questions"]), "usage": {"total_input_tokens": 100, "total_output_tokens": 0}},
        )

    monkeypatch.setattr(
        quick_check,
        "_decisions_client",
        lambda provider=None: GeminiDecisionsTransport(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            api_key="test-key",
            max_retries=0,
        ),
    )

    now = [100.0]
    budget = PaperRunBudget(max_wall_seconds=10.0, max_cost_usd=None, run_kind="flow", clock=lambda: now[0])

    def slow_checkpoint():
        now[0] = 111.0  # Exceeds 10s wall clock during checkpoint loading.
        return "ckpt"

    with paper_run_budget_scope(budget):
        with pytest.raises(PaperRunBudgetExceededError):
            await quick_check.apply_strict_skip(
                ReviewContext(SCOPE, "episode-1", "reviewer"),
                curator_request=QUESTION,
                record=_source(),
                checkpoint_provider=slow_checkpoint,
                advance_work=AsyncMock(),
            )
    record_spy.assert_not_called()


@pytest.mark.asyncio
async def test_reversed_order_tripping_budget_raises_budget_error_not_cancelled():
    """P1 regression: if reversed order trips USD budget and cancels forward, PaperRunBudgetExceededError wins."""
    packet = _single_record_packet(record_count=1, include_validator=False)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    call_index = 0

    class _RaceTransport:
        provider = GEMINI_PROVIDER
        model = "gemini-decision-2"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def ask(self, *, input_text, questions, cache_key=None):
            nonlocal call_index
            call_index += 1
            if call_index == 1:
                # Forward order stays in-flight until cancelled by budget trip.
                await asyncio.sleep(5)
            # Reversed order finishes immediately and crosses the $0.05 cap ($0.10 spend).
            return quick_check.DecisionsCallResult(
                answers=_openai_answers(list(questions)),
                usage={"input": 1_000_000, "cached_input": 0, "cache_write_input": 0, "output": 0},
                request_id="rev-1",
            )

    budget = PaperRunBudget(
        max_wall_seconds=None,
        max_cost_usd=0.05,
        run_kind="flow",
        pricing_snapshot=_gemini_pricing_snapshot(),
    )
    with paper_run_budget_scope(budget):
        async with _RaceTransport() as transport:
            with pytest.raises(PaperRunBudgetExceededError):
                await quick_check.run_check(prepared, transport, cache_key="pkt-race")


@pytest.mark.asyncio
async def test_expired_episode_before_dispatch_never_constructs_http_client(monkeypatch):
    """P2 regression: already-expired episode must not construct or leak an unclosed HTTP client."""
    from datetime import timedelta
    from src.lib.validation_review import admission, reads
    from src.lib.validation_review.admission import ReviewStopped

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "gemini")
    packet = _single_record_packet(record_count=1, include_validator=False)
    monkeypatch.setattr(
        reads,
        "pin_review_packet",
        lambda *a, **kw: ("pkt-exp", copy.deepcopy(packet), admission.now() - timedelta(seconds=1)),
    )
    client_factory = Mock(side_effect=AssertionError("client must not be constructed after deadline expiry"))
    monkeypatch.setattr(quick_check, "_decisions_client", client_factory)

    with pytest.raises(ReviewStopped, match="expired"):
        await quick_check.apply_strict_skip(
            ReviewContext(SCOPE, "episode-1", "reviewer"),
            curator_request=QUESTION,
            record=_source(),
            checkpoint_provider=Mock(),
            advance_work=AsyncMock(),
        )
    client_factory.assert_not_called()


@pytest.mark.asyncio
async def test_gemini_strict_skip_persists_gemini_actor_and_emits_provider_metadata(monkeypatch):
    from src.lib.validation_review import admission, decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "gemini")
    packet = _single_record_packet(record_count=1, include_validator=True)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-gem-1", copy.deepcopy(packet), None))

    recorded = []
    monkeypatch.setattr(
        review_decisions,
        "record_packet_decisions",
        lambda ctx, **kw: recorded.append((ctx, kw)) or {"decision_id": "dec-gem-1", "ready": True, "applied": []},
    )
    ready_status = {"episode_id": "episode-1", "state": "complete", "ready": True}
    monkeypatch.setattr(admission, "status", lambda *a: ready_status)

    events = []
    monkeypatch.setattr(
        "src.lib.openai_agents.extraction_trace_events.write_extraction_trace_event",
        lambda **kw: events.append(kw),
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "answers": _gemini_answers(body["questions"]),
                "usage": {"total_input_tokens": 900, "total_output_tokens": 0},
            },
        )

    monkeypatch.setattr(
        quick_check,
        "_decisions_client",
        lambda provider=None: GeminiDecisionsTransport(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            api_key="test-key",
            max_retries=0,
        ),
    )

    outcome = await quick_check.apply_strict_skip(
        ReviewContext(SCOPE, "episode-1", "reviewer"),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(return_value="ckpt"),
        advance_work=AsyncMock(),
    )

    assert outcome == {"output": None, "review": ready_status}
    [(actor_ctx, kw)] = recorded
    assert actor_ctx.actor_id == "validation_review.quick_check:gemini-decision-2"
    assert kw["operation_id"] == "quick-check-strict-skip:packet-gem-1"
    [event] = events
    payload = event["output_summary"]
    assert payload["provider"] == "gemini"
    assert payload["model"] == "gemini-decision-2"
    assert payload["skipped_reviewer"] is True


def test_normalize_gemini_usage_requires_nonnegative_input_and_output_and_optional_cached():
    assert normalize_gemini_usage({"usage": {"total_input_tokens": 100, "total_output_tokens": 0}}) == {
        "input": 100,
        "cached_input": 0,
        "cache_write_input": 0,
        "output": 0,
    }
    assert normalize_gemini_usage(
        {"usage": {"total_input_tokens": 100, "total_output_tokens": 0, "total_cached_tokens": None}}
    ) == {"input": 100, "cached_input": 0, "cache_write_input": 0, "output": 0}
    # Missing or null total_output_tokens must NOT be fabricated as 0.
    assert normalize_gemini_usage({"usage": {"total_input_tokens": 100}}) is None
    assert normalize_gemini_usage({"usage": {"total_input_tokens": 100, "total_output_tokens": None}}) is None
    assert normalize_gemini_usage({"usage": {"total_input_tokens": -1, "total_output_tokens": 0}}) is None
    assert normalize_gemini_usage({"usage": {"total_input_tokens": True, "total_output_tokens": 0}}) is None
    assert normalize_gemini_usage({}) is None
    with pytest.raises(QuickCheckResponseError):
        normalize_gemini_answers({"answers": []})


@pytest.mark.asyncio
async def test_gemini_400_invalid_request_is_not_retried_and_reports_content_free_sizing():
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "INVALID_REQUEST",
                    "message": "The input token count exceeds the maximum number of tokens allowed (262144)",
                }
            },
        )

    packet = _single_record_packet(record_count=1, include_validator=True)
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    transport = GeminiDecisionsTransport(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        api_key="test-key",
        max_retries=2,
        initial_delay=0.0,
    )
    async with transport:
        outcomes = await quick_check.run_check(prepared, transport, cache_key="pkt-400")

    summary = quick_check.summarize(prepared, outcomes)
    # 2 concurrent orders × 1 attempt each (400 INVALID_REQUEST is never retried).
    assert attempts == 2
    assert summary["status"] == "failed"
    assert summary["error"] == {
        "type": "QuickCheckProviderError",
        "status_code": 400,
        "code": "INVALID_REQUEST",
        "input_chars": len(prepared.calls[0].input),
        "question_count": len(prepared.calls[0].asked),
    }
