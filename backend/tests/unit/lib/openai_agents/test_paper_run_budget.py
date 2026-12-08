"""Unit tests for unified per-paper wall-clock and USD safety budget (KANBAN-2247)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from agents import ModelResponse, ModelSettings, Usage
from agents.models.interface import Model
from openai.types.responses import Response, ResponseCompletedEvent
from openai.types.responses.response_usage import (
    InputTokensDetails as ResponseInputTokensDetails,
    OutputTokensDetails as ResponseOutputTokensDetails,
    ResponseUsage,
)

import src.lib.openai_agents.runner as runner_module  # noqa: F401
from src.lib.batch import processor as batch_processor
from src.lib.cost_ledger.facts import TokenUsage
from src.lib.document_files.readable import SelectedFilesScope
from src.lib.flows import executor as flow_executor
from src.lib.observability import runtime as observability_runtime
from src.lib.openai_agents import paper_run_budget as budget_module
from src.lib.openai_agents.config import (
    get_paper_run_max_cost_usd,
    get_paper_run_max_wall_seconds,
)
from src.lib.openai_agents.curator_errors import classify_failure, failure_for_event
from src.lib.openai_agents.model_request_measurement import (
    MeasuredModel,
    call_measured_direct_request,
)
from src.lib.openai_agents.paper_run_budget import (
    PaperRunBudget,
    PaperRunBudgetExceededError,
    admit_paper_run_budget,
    clear_pricing_snapshot_cache,
    current_paper_run_budget,
    paper_run_budget_scope,
    report_paper_run_budget_exceeded,
    run_paper_budget_child,
)
from src.lib.openai_agents.provider_usage import (
    capture_provider_usage,
    observe_provider_invocations,
)
from src.lib.validation_review.stops import review_stop
from src.models.sql.batch import BatchDocumentStatus, BatchStatus


def _synthetic_pricing_snapshot(
    *,
    provider: str = "openai",
    model: str = "gpt-test",
    input_price_per_token: str = "0.001",
    output_price_per_token: str = "0.002",
    include_optional_buckets: bool = True,
) -> dict:
    prices: dict[str, Decimal] = {
        "input": Decimal(input_price_per_token),
        "output": Decimal(output_price_per_token),
    }
    if include_optional_buckets:
        prices.update(
            {
                "input_cached_tokens": Decimal(input_price_per_token),
                "input_cache_creation": Decimal(input_price_per_token),
                "output_reasoning_tokens": Decimal(output_price_per_token),
            }
        )
    return {
        "schema_version": 1,
        "currency": "USD",
        "source": "unit-test",
        "captured_at": "2026-01-01T00:00:00Z",
        "providers": {
            provider: [
                {
                    "id": f"{provider}:{model}",
                    "unit": "TOKENS",
                    "matchPattern": f"^{model}$",
                    "startDate": "2025-01-01T00:00:00Z",
                    "pricingTiers": [
                        {
                            "name": "standard",
                            "isDefault": True,
                            "prices": prices,
                        }
                    ],
                }
            ]
        },
    }


@pytest.fixture(autouse=True)
def _clean_budget_state(monkeypatch):
    clear_pricing_snapshot_cache()
    monkeypatch.setenv(
        "AGENT_MODEL_CAPACITY_OVERRIDES_JSON",
        '{"gpt-test":{"context_window_tokens":128000,"max_input_tokens":100000,"max_output_tokens":16000}}',
    )
    monkeypatch.setattr(
        "src.lib.openai_agents.context_capacity.NativeCapacityRequest.count",
        AsyncMock(return_value=100),
    )
    yield
    clear_pricing_snapshot_cache()


class _FakeInnerModel(Model):
    def __init__(
        self,
        *,
        model: str = "gpt-test",
        input_tokens: int = 1000,
        output_tokens: int = 500,
        delay_seconds: float = 0.0,
    ) -> None:
        self.model = model
        self._input_tokens = input_tokens
        self._output_tokens = output_tokens
        self._delay_seconds = delay_seconds
        self.calls = 0

    async def get_response(
        self,
        system_instructions,
        input,
        model_settings,
        tools,
        output_schema,
        handoffs,
        tracing,
        *,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        self.calls += 1
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        return ModelResponse(
            output=[],
            usage=Usage(
                requests=1,
                input_tokens=self._input_tokens,
                output_tokens=self._output_tokens,
                total_tokens=self._input_tokens + self._output_tokens,
            ),
            response_id=f"resp-{self.calls}",
        )

    async def stream_response(
        self,
        system_instructions,
        input,
        model_settings,
        tools,
        output_schema,
        handoffs,
        tracing,
        *,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        self.calls += 1
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        response = Response.model_construct(
            id=f"resp-stream-{self.calls}",
            model=self.model,
            usage=ResponseUsage.model_construct(
                input_tokens=self._input_tokens,
                input_tokens_details=ResponseInputTokensDetails.model_construct(
                    cached_tokens=0
                ),
                output_tokens=self._output_tokens,
                output_tokens_details=ResponseOutputTokensDetails.model_construct(
                    reasoning_tokens=0
                ),
                total_tokens=self._input_tokens + self._output_tokens,
            ),
            output=[],
            status="completed",
        )
        yield ResponseCompletedEvent.model_construct(
            type="response.completed",
            response=response,
            sequence_number=1,
        )


def _measured_model(inner: _FakeInnerModel) -> MeasuredModel:
    return MeasuredModel(
        inner,
        agent=SimpleNamespace(name="test-agent"),
        provider_hint="openai",
    )


def test_env_getters_defaults_disable_and_validation(monkeypatch):
    monkeypatch.delenv("PAPER_RUN_MAX_WALL_SECONDS", raising=False)
    monkeypatch.delenv("PAPER_RUN_MAX_COST_USD", raising=False)
    assert get_paper_run_max_wall_seconds() == 3600.0
    assert get_paper_run_max_cost_usd() == 15.0

    monkeypatch.setenv("PAPER_RUN_MAX_WALL_SECONDS", "1200")
    monkeypatch.setenv("PAPER_RUN_MAX_COST_USD", "7.5")
    assert get_paper_run_max_wall_seconds() == 1200.0
    assert get_paper_run_max_cost_usd() == 7.5

    for disabled in ("", "0", "0.0", "  "):
        monkeypatch.setenv("PAPER_RUN_MAX_WALL_SECONDS", disabled)
        monkeypatch.setenv("PAPER_RUN_MAX_COST_USD", disabled)
        assert get_paper_run_max_wall_seconds() is None
        assert get_paper_run_max_cost_usd() is None

    for bad in ("-1", "nan", "inf", "abc"):
        monkeypatch.setenv("PAPER_RUN_MAX_WALL_SECONDS", bad)
        with pytest.raises(ValueError, match="PAPER_RUN_MAX_WALL_SECONDS"):
            get_paper_run_max_wall_seconds()
        monkeypatch.setenv("PAPER_RUN_MAX_COST_USD", bad)
        with pytest.raises(ValueError, match="PAPER_RUN_MAX_COST_USD"):
            get_paper_run_max_cost_usd()


@pytest.mark.asyncio
async def test_measured_model_blocks_on_wall_clock_pre_admit_and_in_flight(monkeypatch):
    sentry_reports: list[dict] = []
    monkeypatch.setattr(
        budget_module,
        "report_runtime_exception",
        lambda exc, **kw: sentry_reports.append({"exc": exc, **kw}) or True,
    )

    now = [100.0]
    inner = _FakeInnerModel()
    model = _measured_model(inner)
    budget = PaperRunBudget(
        max_wall_seconds=10.0,
        max_cost_usd=None,
        run_kind="chat",
        clock=lambda: now[0],
    )

    with paper_run_budget_scope(budget):
        await model.get_response(
            "sys", "hello", ModelSettings(), [], None, [], SimpleNamespace()
        )
        assert inner.calls == 1

        # Advance past wall-clock deadline -> next call must NOT reach provider
        now[0] = 110.5
        with pytest.raises(PaperRunBudgetExceededError) as exc_info:
            await model.get_response(
                "sys", "hello again", ModelSettings(), [], None, [], SimpleNamespace()
            )
        assert inner.calls == 1
        assert exc_info.value.limit_type == "wall_clock"
        assert "safety time limit" in exc_info.value.curator_message
        assert "preserved" in exc_info.value.curator_message

        advice = model.get_retry_advice(SimpleNamespace(error=exc_info.value))
        assert advice.suggested is False
        assert advice.replay_safety == "unsafe"

    assert len(sentry_reports) == 1
    assert sentry_reports[0]["include_request"] is False
    assert sentry_reports[0]["tags"]["budget_limit_type"] == "wall_clock"

    # In-flight call exceeding remaining wall clock is interrupted cleanly
    slow_inner = _FakeInnerModel(delay_seconds=0.5)
    slow_model = _measured_model(slow_inner)
    short_budget = PaperRunBudget(
        max_wall_seconds=0.05,
        max_cost_usd=None,
        run_kind="flow",
    )
    with paper_run_budget_scope(short_budget):
        with pytest.raises(PaperRunBudgetExceededError) as inflight_exc:
            await slow_model.get_response(
                "sys", "slow", ModelSettings(), [], None, [], SimpleNamespace()
            )
        assert inflight_exc.value.limit_type == "wall_clock"


@pytest.mark.asyncio
async def test_measured_model_accumulates_live_usd_cost_and_stops_on_limit(monkeypatch):
    sentry_reports: list[dict] = []
    monkeypatch.setattr(
        budget_module,
        "report_runtime_exception",
        lambda exc, **kw: sentry_reports.append({"exc": exc, **kw}) or True,
    )

    # 1000 input * $0.001 + 500 output * $0.002 = $2.00 per call; limit $3.50
    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.001",
        output_price_per_token="0.002",
    )
    inner = _FakeInnerModel(input_tokens=1000, output_tokens=500)
    model = _measured_model(inner)
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("3.50"),
        run_kind="flow",
        pricing_snapshot=snapshot,
    )

    with paper_run_budget_scope(budget):
        # Call 1: $2.00 spent -> allowed
        await model.get_response(
            "sys", "turn 1", ModelSettings(), [], None, [], SimpleNamespace()
        )
        assert inner.calls == 1
        assert budget.spent_usd == Decimal("2.000")
        assert not budget.is_exceeded

        # Call 2: brings total to $4.00 >= $3.50 -> raises immediately after outcome
        with pytest.raises(PaperRunBudgetExceededError) as exc_info:
            await model.get_response(
                "sys", "turn 2", ModelSettings(), [], None, [], SimpleNamespace()
            )
        assert inner.calls == 2
        assert budget.spent_usd == Decimal("4.000")
        assert exc_info.value.limit_type == "cost_usd"
        assert "$3.50 USD" in exc_info.value.curator_message
        assert "preserved" in exc_info.value.curator_message

        # Call 3 (streaming) and direct call must NOT be admitted to provider
        with pytest.raises(PaperRunBudgetExceededError):
            async for _ in model.stream_response(
                "sys", "turn 3", ModelSettings(), [], None, [], SimpleNamespace()
            ):
                pass
        assert inner.calls == 2

        direct_called = False

        async def _fake_direct(**_kw):
            nonlocal direct_called
            direct_called = True
            return SimpleNamespace(id="direct-1")

        with pytest.raises(PaperRunBudgetExceededError):
            await call_measured_direct_request(
                provider="openai",
                api="responses.create",
                surface="test_direct",
                call=_fake_direct,
                kwargs={"model": "gpt-test", "input": "hello"},
            )
        assert direct_called is False

    assert len(sentry_reports) == 1
    assert sentry_reports[0]["tags"]["budget_limit_type"] == "cost_usd"


@pytest.mark.asyncio
async def test_measured_stream_response_dedup_and_minimal_snapshot_buckets():
    # Even when a provider snapshot omits unbilled buckets like input_cache_creation,
    # live USD estimation still prices recorded input/output tokens cleanly.
    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.001",
        output_price_per_token="0.002",
        include_optional_buckets=False,
    )
    inner = _FakeInnerModel(input_tokens=1000, output_tokens=500)
    model = _measured_model(inner)
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("10.00"),
        run_kind="chat",
        pricing_snapshot=snapshot,
    )

    with paper_run_budget_scope(budget):
        events = [
            ev
            async for ev in model.stream_response(
                "sys", "stream 1", ModelSettings(), [], None, [], SimpleNamespace()
            )
        ]
        assert len(events) == 1
        assert budget.spent_usd == Decimal("2.000")

        # Duplicate request_id recording does not double-count
        budget.record_usage(
            request_id="dup-req-1",
            provider="openai",
            model="gpt-test",
            token_usage=TokenUsage(input_tokens=1000, output_tokens=0, total_tokens=1000),
            timestamp=datetime.now(timezone.utc),
        )
        budget.record_usage(
            request_id="dup-req-1",
            provider="openai",
            model="gpt-test",
            token_usage=TokenUsage(input_tokens=1000, output_tokens=0, total_tokens=1000),
            timestamp=datetime.now(timezone.utc),
        )
        assert budget.spent_usd == Decimal("3.000")


def test_unpriced_nonzero_usage_reports_once_per_paper_outside_lock(monkeypatch):
    reports = []

    def capture(exc, **kwargs):
        reports.append((exc, kwargs, budget._lock.locked()))
        return True

    monkeypatch.setattr(budget_module, "report_runtime_exception", capture)
    for _ in range(2):
        reports.clear()
        budget = PaperRunBudget(
            max_wall_seconds=None,
            max_cost_usd=Decimal("10"),
            pricing_snapshot=_synthetic_pricing_snapshot(),
            run_kind="private-paper-kind",
        )
        cases = (
            (TokenUsage(), 0),
            (TokenUsage(input_tokens=0, output_tokens=0, total_tokens=0), 0),
            (TokenUsage(cache_write_tokens=4), 1),
            (TokenUsage(total_tokens=10), 1),
        )
        for idx, (usage, expected_reports) in enumerate(cases):
            budget.record_usage(
                request_id=f"private-request-{idx}",
                provider="private-provider",
                model="private-model",
                token_usage=usage,
            )
            assert len(reports) == expected_reports
        assert budget.spent_usd == 0

        exc, kwargs, lock_held = reports[0]
        assert not lock_held
        assert kwargs["include_request"] is False
        assert kwargs["operation"] == "paper_run_budget_unpriced_usage"
        assert kwargs["tags"]["failure_category"] == "paper_run_budget_unpriced_usage"
        assert exc.__cause__ is None and exc.__context__ is None
        assert "private-" not in repr((exc, kwargs))


def test_disabled_usd_budget_skips_unpriced_usage_alert(monkeypatch):
    report = Mock()
    monkeypatch.setattr(budget_module, "report_runtime_exception", report)
    budget = PaperRunBudget(
        max_wall_seconds=None,
        max_cost_usd=None,
        pricing_snapshot=_synthetic_pricing_snapshot(),
        run_kind="chat",
    )
    budget.record_usage(
        request_id="unpriced",
        provider="openai",
        model="unpriced",
        token_usage=TokenUsage(input_tokens=10),
    )
    report.assert_not_called()


def test_missing_pricing_snapshot_logs_single_warning_and_keeps_wall_clock(caplog, monkeypatch):
    report = Mock()
    monkeypatch.setattr(budget_module, "report_runtime_exception", report)
    now = [0.0]
    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.paper_run_budget"):
        budget = PaperRunBudget(
            max_wall_seconds=5.0,
            max_cost_usd=Decimal("15.0"),
            run_kind="batch",
            pricing_snapshot=None,
            pricing_load_reason="no_pricing_snapshot_configured",
            clock=lambda: now[0],
        )
        for idx in range(3):
            budget.record_usage(
                request_id=f"req-{idx}",
                provider="openai",
                model="gpt-test",
                token_usage=TokenUsage(input_tokens=10_000, output_tokens=5_000, total_tokens=15_000),
            )

    warnings = [
        rec for rec in caplog.records if "USD cost estimation unavailable" in rec.getMessage()
    ]
    assert len(warnings) == 1
    report.assert_not_called()
    assert not budget.is_exceeded

    now[0] = 6.0
    with pytest.raises(PaperRunBudgetExceededError) as exc_info:
        budget.check_before_admit()
    assert exc_info.value.limit_type == "wall_clock"


def test_benchmark_budget_is_isolated_from_paper_run_budget():
    budget = PaperRunBudget(
        max_wall_seconds=0.0,
        max_cost_usd=Decimal("0.01"),
        run_kind="chat",
    )
    # Force an already-exceeded paper budget in outer context
    with pytest.raises(PaperRunBudgetExceededError):
        budget.check_before_admit()

    with capture_provider_usage():
        with paper_run_budget_scope(run_kind="flow") as scoped:
            assert scoped is None
        with paper_run_budget_scope(budget):
            admit_paper_run_budget()  # Must NOT raise under benchmark usage capture

    with observe_provider_invocations(lambda _record: None):
        with paper_run_budget_scope(budget):
            admit_paper_run_budget()  # Must NOT raise under benchmark observer


@pytest.mark.asyncio
async def test_parallel_workers_and_sync_callbacks_cancelled_when_budget_trips(monkeypatch):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.01",
        output_price_per_token="0.01",
    )
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("1.00"),
        run_kind="flow",
        pricing_snapshot=snapshot,
    )

    sibling_started = asyncio.Event()
    sibling_cancelled = asyncio.Event()
    sync_wakeup = threading.Event()
    assert budget.register_sync_cancel_callback(sync_wakeup.set) is True

    async def sibling_worker():
        sibling_started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise

    async def tripping_worker():
        await sibling_started.wait()
        budget.record_usage(
            request_id="trip-1",
            provider="openai",
            model="gpt-test",
            token_usage=TokenUsage(input_tokens=150, output_tokens=0, total_tokens=150),
        )
        budget.check_before_admit()

    with paper_run_budget_scope(budget):
        t1 = asyncio.create_task(run_paper_budget_child(sibling_worker))
        t2 = asyncio.create_task(run_paper_budget_child(tripping_worker))
        results = await asyncio.gather(t1, t2, return_exceptions=True)

    assert isinstance(results[0], PaperRunBudgetExceededError)
    assert isinstance(results[1], PaperRunBudgetExceededError)
    assert sibling_cancelled.is_set()
    assert sync_wakeup.is_set()
    assert budget.register_sync_cancel_callback(lambda: None) is False


def test_model_visible_tool_error_reraises_paper_run_budget_exceeded():
    from agr_ai_curation_runtime.function_tools import model_visible_tool_error

    exc = PaperRunBudgetExceededError(
        limit_type="cost_usd",
        limit=15.0,
        observed=15.05,
        run_kind="chat",
    )
    with pytest.raises(PaperRunBudgetExceededError) as exc_info:
        model_visible_tool_error(SimpleNamespace(tool_name="any_tool"), exc)
    assert exc_info.value is exc


def test_routed_provider_usage_deduplicates_with_measurement_and_ignores_missing_usage():
    from src.lib.openai_agents.model_request_measurement import (
        provider_measurement_scope,
    )
    from src.lib.openai_agents.paper_run_budget import (
        record_paper_run_measurement_usage,
        record_paper_run_provider_usage,
    )

    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.001",
        output_price_per_token="0.002",
    )
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("10.00"),
        run_kind="chat",
        pricing_snapshot=snapshot,
    )
    measurement = {
        "measurement_id": "meas-routed-1",
        "provider": "openai",
        "model": "gpt-test",
    }

    with paper_run_budget_scope(budget), provider_measurement_scope(measurement):
        # First, a missing-usage provider record arrives with no explicit model_request_id:
        # must NOT poison _recorded_request_ids for the subsequent real outcome.
        record_paper_run_provider_usage(
            SimpleNamespace(
                model_request_id=None,
                actual_provider="openai",
                actual_model="gpt-test",
                accounting_usage=TokenUsage(),
            )
        )
        # Next, a real usage provider record arrives (model_request_id=None -> falls back to measurement_id).
        record_paper_run_provider_usage(
            SimpleNamespace(
                model_request_id=None,
                actual_provider="openai",
                actual_model="gpt-test",
                accounting_usage=TokenUsage(
                    input_tokens=1000,
                    output_tokens=500,
                    total_tokens=1500,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    reasoning_tokens=0,
                ),
            )
        )
        # Finally, MeasuredModel.record_outcome records the same measurement_id -> must NOT double-count.
        record_paper_run_measurement_usage(
            measurement,
            usage={
                "status": "reported",
                "input_tokens": 1000,
                "output_tokens": 500,
                "total_tokens": 1500,
                "cached_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
        )

    assert budget.spent_usd == Decimal("2.000")


@pytest.mark.asyncio
async def test_guarded_paper_budget_await_skips_factory_on_pre_admit_rejection():
    from src.lib.openai_agents.paper_run_budget import guarded_paper_budget_await

    budget = PaperRunBudget(max_wall_seconds=0.0, max_cost_usd=None, run_kind="chat")
    with pytest.raises(PaperRunBudgetExceededError):
        budget.check_before_admit()

    factory_called = False

    def _never_construct():
        nonlocal factory_called
        factory_called = True

        async def _inner():
            return "unreachable"

        return _inner()

    with paper_run_budget_scope(budget):
        with pytest.raises(PaperRunBudgetExceededError):
            await guarded_paper_budget_await(_never_construct)

    assert factory_called is False


def test_sanitized_sentry_capture_redacts_sensitive_strings_and_reports_once(monkeypatch):
    captured = {
        "exceptions": [],
        "tags": [],
        "contexts": [],
        "event_processors": [],
        "fingerprints": [],
    }

    class _FakeScope:
        def set_level(self, _level):
            pass

        def add_event_processor(self, processor):
            captured["event_processors"].append(processor)

        def set_tag(self, key, value):
            captured["tags"].append((key, value))

        def set_context(self, key, value):
            captured["contexts"].append((key, value))

        @property
        def fingerprint(self):
            return None

        @fingerprint.setter
        def fingerprint(self, value):
            captured["fingerprints"].append(value)

    class _FakeNewScope:
        def __enter__(self):
            return _FakeScope()

        def __exit__(self, *_args):
            return False

    def _capture(exc):
        captured["exceptions"].append(exc)
        return "evt-budget-1"

    fake_sentry = SimpleNamespace(
        new_scope=lambda: _FakeNewScope(),
        capture_exception=_capture,
    )
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sentry)

    secret_curator_text = "CONFIDENTIAL_CURATOR_PROMPT_XYZ"
    secret_filename = "private_manuscript_99999.pdf"
    secret_token = "sk-live-secret-token-12345"

    try:
        try:
            raise RuntimeError(
                f"Failed while reading {secret_filename} for '{secret_curator_text}' with {secret_token}"
            )
        except RuntimeError as inner_err:
            raise PaperRunBudgetExceededError(
                limit_type="cost_usd",
                limit=15.0,
                observed=15.42,
                run_kind="chat",
                spent_usd=15.42,
                elapsed_seconds=412.5,
            ) from inner_err
    except PaperRunBudgetExceededError as exc:
        first = report_paper_run_budget_exceeded(exc)
        second = report_paper_run_budget_exceeded(exc)

    assert first is True
    assert second is False
    assert len(captured["exceptions"]) == 1
    # include_request=False installs the _omit_request processor
    assert observability_runtime._omit_request in captured["event_processors"]
    sample_event = {"request": {"url": "https://example/secret", "data": secret_curator_text}}
    cleaned_event = observability_runtime._omit_request(sample_event, {})
    assert "request" not in cleaned_event

    sent_exc = captured["exceptions"][0]
    assert isinstance(sent_exc, PaperRunBudgetExceededError)
    assert sent_exc.__cause__ is None
    assert sent_exc.__context__ is None

    serialized_payload = repr(
        (str(sent_exc), captured["tags"], captured["contexts"])
    )
    for sensitive in (secret_curator_text, secret_filename, secret_token):
        assert sensitive not in serialized_payload

    tag_map = dict(captured["tags"])
    assert tag_map["failure_category"] == "paper_run_budget_exceeded"
    assert tag_map["budget_limit_type"] == "cost_usd"
    assert tag_map["run_kind"] == "chat"
    assert tag_map["runtime_component"] == "paper_run_budget"

    context_map = dict(captured["contexts"])
    runtime_ctx = context_map["runtime_exception"]
    assert runtime_ctx["limit_type"] == "cost_usd"
    assert runtime_ctx["limit"] == 15.0
    assert runtime_ctx["observed"] == 15.42


def test_review_stop_and_curator_errors_treat_budget_stop_as_terminal():
    exc = PaperRunBudgetExceededError(
        limit_type="wall_clock",
        limit=3600.0,
        observed=3602.0,
        run_kind="flow",
    )
    # Never downgraded to soft review pause
    assert review_stop(exc) is None

    # CancelledError under an exceeded budget is also never downgraded to soft interrupted
    budget = PaperRunBudget(max_wall_seconds=0.0, max_cost_usd=None, run_kind="flow")
    with pytest.raises(PaperRunBudgetExceededError):
        budget.check_before_admit()
    with paper_run_budget_scope(budget):
        assert review_stop(asyncio.CancelledError()) is None

    classified = classify_failure(exc)
    assert classified.category == "paper_run_budget_exceeded"
    assert classified.retryable is False
    assert "60 minutes" in classified.message
    assert "preserved" in classified.message

    event_failure = failure_for_event(
        {"error_type": "PaperRunBudgetExceededError", "message": exc.curator_message}
    )
    assert event_failure.category == "paper_run_budget_exceeded"
    assert event_failure.retryable is False


@pytest.mark.asyncio
async def test_chat_runner_emits_error_events_and_not_run_finished_on_budget_stop(monkeypatch):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    monkeypatch.setattr(runner_module, "get_langfuse", lambda: None)

    async def _raise_budget(*_args, **_kwargs):
        budget = current_paper_run_budget()
        assert budget is not None
        assert budget.run_kind == "chat"
        raise PaperRunBudgetExceededError(
            limit_type="cost_usd",
            limit=15.0,
            observed=15.25,
            run_kind="chat",
        )
        yield  # pragma: no cover

    monkeypatch.setattr(runner_module, "_run_agent_with_chat_review", _raise_budget)

    events = [
        event
        async for event in runner_module.run_agent_streamed(
            context_messages=[{"role": "user", "content": "Extract findings"}],
            user_id="user-1",
            session_id="sess-1",
            agent=SimpleNamespace(name="supervisor", model="gpt-test"),
        )
    ]

    event_types = [e.get("type") for e in events]
    assert "SUPERVISOR_ERROR" in event_types
    assert "RUN_ERROR" in event_types
    assert "RUN_FINISHED" not in event_types

    run_error = next(e for e in events if e.get("type") == "RUN_ERROR")
    data = run_error["data"]
    assert data["error_type"] == "PaperRunBudgetExceededError"
    assert data["failure_category"] == "paper_run_budget_exceeded"
    assert "$15.00 USD" in data["message"]
    assert "preserved" in data["message"]


@pytest.mark.asyncio
async def test_flow_executor_marks_failed_and_preserves_saved_step_results_on_budget_stop(
    monkeypatch,
):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    monkeypatch.setattr(
        flow_executor,
        "create_flow_supervisor",
        lambda **kw: SimpleNamespace(
            name="sup",
            _flow_execution_state={
                "completed_steps": [],
                "evidence_registry": SimpleNamespace(records=lambda: []),
                "persisted_extraction_results": [saved_ref],
            },
        ),
    )

    saved_ref = {
        "extraction_result_id": "ext-saved-1",
        "agent_key": "extractor_step_1",
    }

    async def _fake_run_agent_streamed(**_kwargs):
        budget = current_paper_run_budget()
        assert budget is not None
        assert budget.run_kind == "flow"
        # Step 1 committed an extraction result earlier in the run
        yield {
            "type": "TOOL_COMPLETE",
            "data": {"tool_name": "step_1"},
            "extraction_result_ref": saved_ref,
        }
        # Step 2 then trips the safety limit
        raise PaperRunBudgetExceededError(
            limit_type="wall_clock",
            limit=3600.0,
            observed=3601.0,
            run_kind="flow",
        )

    monkeypatch.setattr(
        "src.lib.openai_agents.runner.run_agent_streamed",
        _fake_run_agent_streamed,
    )

    flow_def = {
        "version": "1.1",
        "entry_node_id": "n1",
        "nodes": [
            {
                "id": "n1",
                "type": "task_input",
                "position": {"x": 0, "y": 0},
                "data": {"agent_id": "task_input", "task_instructions": "Extract"},
            },
            {
                "id": "n2",
                "type": "agent",
                "position": {"x": 200, "y": 0},
                "data": {"agent_id": "gene", "step_goal": "Extract genes"},
            },
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    flow = SimpleNamespace(
        id=uuid4(),
        name="Single Paper Flow",
        flow_definition=flow_def,
        execution_spec=None,
    )

    events = [
        event
        async for event in flow_executor.execute_flow(
            flow=flow,
            user_id="user-1",
            session_id="sess-flow-1",
        )
    ]

    flow_errors = [e for e in events if e.get("type") == "FLOW_ERROR"]
    flow_finished = [e for e in events if e.get("type") == "FLOW_FINISHED"]
    assert len(flow_errors) == 1
    assert len(flow_finished) == 1
    finished_data = flow_finished[0]["data"]
    assert finished_data["status"] == "failed"
    assert finished_data["error_type"] == "PaperRunBudgetExceededError"
    assert finished_data["budget_limit_type"] == "wall_clock"
    assert "60 minutes" in finished_data["failure_reason"]
    assert "preserved" in finished_data["failure_reason"]
    # Earlier saved extraction result reference is preserved, never wiped
    assert saved_ref in finished_data["extraction_result_refs"]


def test_batch_processor_marks_doc_failed_preserves_saved_work_and_isolates_papers(
    monkeypatch,
):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    monkeypatch.setattr(
        "src.lib.validation_review.admission.create_scope",
        lambda *a, **kw: "batch-scope",
    )

    batch = SimpleNamespace(
        id=uuid4(),
        user_id=7,
        status=BatchStatus.RUNNING,
        total_documents=2,
        completed_documents=0,
        failed_documents=0,
        skipped_documents=0,
        active_group_ids=["GROUP_A"],
        lease_owner=None,
        lease_expires_at=None,
    )
    doc_1 = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        position=0,
        status=BatchDocumentStatus.PENDING,
        selected_file_ids=[str(uuid4())],
        files_read=None,
        skip_reason=None,
        result_files=[{"file_id": "already-saved-tsv"}],
        output_status=None,
        output_branches=None,
        review_session_ids=["rev-saved-1"],
        processing_time_ms=None,
        processed_at=None,
        error_message=None,
    )
    doc_2 = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        position=1,
        status=BatchDocumentStatus.PENDING,
        selected_file_ids=[str(uuid4())],
        files_read=None,
        skip_reason=None,
        result_files=None,
        output_status=None,
        output_branches=None,
        review_session_ids=None,
        processing_time_ms=None,
        processed_at=None,
        error_message=None,
    )
    batch.documents = [doc_1, doc_2]
    flow = SimpleNamespace(name="Batch Flow", flow_definition={})

    class _FakeDB:
        def get(self, model, identifier):
            if model is batch_processor.Batch:
                return batch
            if model is batch_processor.BatchDocument:
                return doc_1 if identifier == doc_1.id else doc_2
            return None

        def refresh(self, *_a, **_kw):
            pass

        def commit(self):
            pass

        def rollback(self):
            pass

        def execute(self, *_a, **_kw):
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: []),
                all=lambda: [],
                scalar_one_or_none=lambda: None,
                rowcount=1,
            )

        def close(self):
            pass

    monkeypatch.setattr(
        batch_processor,
        "_resolve_batch_document_reading_scope",
        lambda _db, _b, d: (
            "paper.pdf",
            SelectedFilesScope(str(d.document_id), frozenset(d.selected_file_ids)),
        ),
    )
    monkeypatch.setattr(
        batch_processor.BatchService,
        "recompute_batch_counters",
        lambda _self, _batch: None,
    )
    monkeypatch.setattr(
        batch_processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )
    monkeypatch.setattr(
        batch_processor,
        "inaccessible_flow_agent_keys",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        batch_processor,
        "_validate_file_ownership",
        lambda *_a, **_kw: True,
    )

    seen_budgets: list[PaperRunBudget] = []

    async def _fake_execute_flow_for_doc(**kwargs):
        active = current_paper_run_budget()
        assert active is not None
        assert active.run_kind == "batch"
        seen_budgets.append(active)
        if kwargs["document_id"] == str(doc_1.document_id):
            raise PaperRunBudgetExceededError(
                limit_type="cost_usd",
                limit=15.0,
                observed=15.10,
                run_kind="batch",
            )
        return (
            [{"file_id": "doc-2-tsv"}],
            [],
            "ready",
            [],
            None,
            None,
        )

    monkeypatch.setattr(
        batch_processor,
        "_execute_flow_for_document",
        _fake_execute_flow_for_doc,
    )

    with batch_processor.document_cancellation_scope():
        with pytest.raises(PaperRunBudgetExceededError):
            batch_processor._process_single_document(
                batch_id=batch.id,
                batch_doc_id=doc_1.id,
                flow=flow,
                cognito_sub="user-7",
                stop_signal=batch_processor._BatchStopSignal(batch.id),
                session_factory=lambda: _FakeDB(),
            )
        batch_processor._process_single_document(
            batch_id=batch.id,
            batch_doc_id=doc_2.id,
            flow=flow,
            cognito_sub="user-7",
            stop_signal=batch_processor._BatchStopSignal(batch.id),
            session_factory=lambda: _FakeDB(),
        )

    assert len(seen_budgets) == 2
    assert seen_budgets[0] is not seen_budgets[1]
    assert doc_1.status == BatchDocumentStatus.FAILED
    assert "$15.00 USD" in (doc_1.error_message or "")
    assert "preserved" in (doc_1.error_message or "")
    # Earlier saved results on doc_1 are preserved intact
    assert doc_1.result_files == [{"file_id": "already-saved-tsv"}]
    assert doc_1.review_session_ids == ["rev-saved-1"]
    # Doc 2 gets its own fresh per-paper budget and completes normally
    assert doc_2.status == BatchDocumentStatus.COMPLETED


@pytest.mark.asyncio
async def test_interleaved_chat_and_flow_streams_do_not_bleed_paper_budget_context(monkeypatch):
    monkeypatch.setattr(runner_module, "get_langfuse", lambda: None)
    seen_chat_budgets: dict[str, list[PaperRunBudget]] = {"paper-1": [], "paper-2": []}

    async def _fake_chat_review(*, user_message, **_kwargs):
        seen_chat_budgets[user_message].append(current_paper_run_budget())
        yield {"type": "TEXT_DELTA", "data": {"delta": "chunk-1"}}
        seen_chat_budgets[user_message].append(current_paper_run_budget())
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    monkeypatch.setattr(runner_module, "_run_agent_with_chat_review", _fake_chat_review)

    s1 = runner_module.run_agent_streamed(
        context_messages=[{"role": "user", "content": "paper-1"}],
        user_id="user-1",
        session_id="paper-1",
        agent=SimpleNamespace(name="sup", model="gpt-test"),
    )
    s2 = runner_module.run_agent_streamed(
        context_messages=[{"role": "user", "content": "paper-2"}],
        user_id="user-1",
        session_id="paper-2",
        agent=SimpleNamespace(name="sup", model="gpt-test"),
    )
    try:
        # Advance s1 past RUN_STARTED + SUPERVISOR_START into first _fake_chat_review yield
        while True:
            ev1 = await anext(s1)
            assert current_paper_run_budget() is None  # Never leaked across yield!
            if ev1.get("type") == "TEXT_DELTA":
                break
        while True:
            ev2 = await anext(s2)
            assert current_paper_run_budget() is None  # Never leaked across yield!
            if ev2.get("type") == "TEXT_DELTA":
                break
        # Resume s1, then s2
        ev1_end = await anext(s1)
        assert ev1_end.get("type") == "RUN_FINISHED"
        assert current_paper_run_budget() is None
        ev2_end = await anext(s2)
        assert ev2_end.get("type") == "RUN_FINISHED"
        assert current_paper_run_budget() is None
    finally:
        await s1.aclose()
        await s2.aclose()

    assert len(seen_chat_budgets["paper-1"]) == 2
    assert len(seen_chat_budgets["paper-2"]) == 2
    assert seen_chat_budgets["paper-1"][0] is seen_chat_budgets["paper-1"][1]
    assert seen_chat_budgets["paper-2"][0] is seen_chat_budgets["paper-2"][1]
    assert seen_chat_budgets["paper-1"][0] is not seen_chat_budgets["paper-2"][0]


@pytest.mark.asyncio
async def test_active_wall_clock_timer_cancels_blocked_tool_and_sync_wait(monkeypatch):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    budget = PaperRunBudget(
        max_wall_seconds=0.06,
        max_cost_usd=None,
        run_kind="flow",
    )
    sync_wakeup = threading.Event()
    assert budget.register_sync_cancel_callback(sync_wakeup.set) is True
    budget.start_wall_timer()

    async def _blocked_non_llm_tool():
        await asyncio.sleep(5.0)

    try:
        with paper_run_budget_scope(budget):
            with pytest.raises(PaperRunBudgetExceededError) as exc_info:
                await run_paper_budget_child(_blocked_non_llm_tool)
        assert exc_info.value.limit_type == "wall_clock"
        assert sync_wakeup.wait(timeout=1.0)
    finally:
        budget.close()


@pytest.mark.asyncio
async def test_two_concurrent_streamed_specialists_cost_trip_cancels_sibling(monkeypatch):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    from src.lib.openai_agents.paper_run_budget import guarded_paper_budget_await

    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.01",
        output_price_per_token="0.01",
    )
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("1.00"),
        run_kind="chat",
        pricing_snapshot=snapshot,
    )
    spec_b_entered = asyncio.Event()
    spec_b_cancelled = asyncio.Event()

    async def _specialist_b():
        spec_b_entered.set()
        try:
            return await guarded_paper_budget_await(lambda: asyncio.sleep(30.0))
        except PaperRunBudgetExceededError:
            spec_b_cancelled.set()
            raise

    async def _specialist_a():
        await spec_b_entered.wait()
        budget.record_usage(
            request_id="spec-a-call",
            provider="openai",
            model="gpt-test",
            token_usage=TokenUsage(input_tokens=150, output_tokens=0, total_tokens=150),
        )
        budget.check_before_admit()

    with paper_run_budget_scope(budget):
        task_b = asyncio.create_task(run_paper_budget_child(_specialist_b))
        task_a = asyncio.create_task(run_paper_budget_child(_specialist_a))
        outcomes = await asyncio.gather(task_a, task_b, return_exceptions=True)

    assert isinstance(outcomes[0], PaperRunBudgetExceededError)
    assert isinstance(outcomes[1], PaperRunBudgetExceededError)
    assert outcomes[0].limit_type == "cost_usd"
    assert outcomes[1].limit_type == "cost_usd"
    assert spec_b_cancelled.is_set()


@pytest.mark.asyncio
async def test_record_outcome_thread_does_not_cancel_owning_task_before_history_commit(monkeypatch):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    history_committed: list[str] = []

    async def _fake_record_model_history(_history, kind, _payload, *, outcome=None):
        history_committed.append(f"{kind}:{outcome}")

    monkeypatch.setattr(
        "src.lib.openai_agents.run_history.record_model_history",
        _fake_record_model_history,
    )
    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.01",
        output_price_per_token="0.01",
    )
    inner = _FakeInnerModel(input_tokens=200, output_tokens=10)
    model = _measured_model(inner)
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("1.00"),
        run_kind="chat",
        pricing_snapshot=snapshot,
    )

    with paper_run_budget_scope(budget):
        with budget.track_current_task():
            with pytest.raises(PaperRunBudgetExceededError) as exc_info:
                await model.get_response(
                    "sys", "turn", ModelSettings(), [], None, [], SimpleNamespace()
                )
    assert exc_info.value.limit_type == "cost_usd"
    assert "model_output:completed" in history_committed


def test_paper_run_budget_error_does_not_mask_unrelated_storage_errors():
    from src.lib.openai_agents.paper_run_budget import paper_run_budget_error

    budget = PaperRunBudget(max_wall_seconds=0.0, max_cost_usd=None, run_kind="chat")
    with pytest.raises(PaperRunBudgetExceededError):
        budget.check_before_admit()

    with paper_run_budget_scope(budget):
        unrelated = RuntimeError("HistoryStorageUnavailable: disk full")
        assert paper_run_budget_error(unrelated) is None
        assert paper_run_budget_error(asyncio.CancelledError()) is budget.exceeded_error


@pytest.mark.asyncio
async def test_configured_pricing_snapshot_load_failure_raises_and_nonzero_unpriced_buckets_not_zeroed(
    monkeypatch, caplog
):
    from src.lib.openai_agents.paper_run_budget import PaperRunBudgetPricingSnapshotError

    monkeypatch.setenv("COST_PRICING_SNAPSHOT_ID", "sha256-missing-snapshot")
    monkeypatch.setattr(
        budget_module,
        "load_snapshot",
        lambda _db, _sid: (_ for _ in ()).throw(LookupError("missing")),
    )
    with pytest.raises(PaperRunBudgetPricingSnapshotError):
        PaperRunBudget.from_env(run_kind="batch")
    with pytest.raises(PaperRunBudgetPricingSnapshotError):
        await PaperRunBudget.from_env_async(run_kind="chat")

    # Nonzero reported reasoning_tokens against a snapshot lacking output_reasoning_tokens
    # must NOT be silently zeroed, and must NOT permanently consume request_id.
    minimal_snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.001",
        output_price_per_token="0.002",
        include_optional_buckets=False,
    )
    budget = PaperRunBudget(
        max_wall_seconds=3600.0,
        max_cost_usd=Decimal("10.00"),
        run_kind="chat",
        pricing_snapshot=minimal_snapshot,
    )
    report = Mock(side_effect=RuntimeError("private-reporter-error"))
    monkeypatch.setattr(budget_module, "report_runtime_exception", report)
    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.paper_run_budget"):
        budget.record_usage(
            request_id="req-reasoning-1",
            provider="openai",
            model="gpt-test",
            token_usage=TokenUsage(
                input_tokens=1000,
                output_tokens=500,
                total_tokens=1500,
                cache_read_tokens=0,
                cache_write_tokens=0,
                reasoning_tokens=200,
            ),
        )
    assert budget.spent_usd == Decimal("0")
    assert "req-reasoning-1" not in budget._recorded_request_ids
    report.assert_called_once()
    assert "private-reporter-error" not in caplog.text
    budget.check_before_admit()

    # If the same request_id later arrives with a priceable usage shape (or snapshot),
    # it is still charged once because the unpriced attempt did not poison dedup.
    budget.pricing_snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.001",
        output_price_per_token="0.002",
        include_optional_buckets=True,
    )
    budget.record_usage(
        request_id="req-reasoning-1",
        provider="openai",
        model="gpt-test",
        token_usage=TokenUsage(
            input_tokens=1000,
            output_tokens=500,
            total_tokens=1500,
            cache_read_tokens=0,
            cache_write_tokens=0,
            reasoning_tokens=200,
        ),
    )
    assert budget.spent_usd == Decimal("2.000")
    assert "req-reasoning-1" in budget._recorded_request_ids
    report.assert_called_once()


def test_end_to_end_flow_and_batch_preserve_saved_file_and_review_session_on_budget_stop(
    monkeypatch,
):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    monkeypatch.setattr(
        "src.lib.validation_review.admission.create_scope",
        lambda *a, **kw: "batch-scope",
    )

    saved_file = {
        "file_id": "file-saved-99",
        "filename": "genes.tsv",
        "format": "tsv",
        "download_url": "/api/files/file-saved-99/download",
    }
    monkeypatch.setattr(
        flow_executor,
        "create_flow_supervisor",
        lambda **kw: SimpleNamespace(
            name="sup",
            _flow_execution_state={
                "completed_steps": [],
                "evidence_registry": SimpleNamespace(records=lambda: []),
                "persisted_extraction_results": [
                    {"extraction_result_id": "ext-1", "agent_key": "gene"}
                ],
                "curation_handoff": {
                    "review_session_ids": ["rev-session-42"],
                    "adapter_keys": ["gene"],
                },
            },
        ),
    )

    async def _fake_streamed(**_kwargs):
        yield {"type": "FILE_READY", "details": dict(saved_file)}
        raise PaperRunBudgetExceededError(
            limit_type="cost_usd",
            limit=15.0,
            observed=15.35,
            run_kind="batch",
        )

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", _fake_streamed)

    batch = SimpleNamespace(
        id=uuid4(),
        user_id=7,
        status=BatchStatus.RUNNING,
        total_documents=1,
        completed_documents=0,
        failed_documents=0,
        skipped_documents=0,
        active_group_ids=["GROUP_A"],
        lease_owner=None,
        lease_expires_at=None,
    )
    doc = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        position=0,
        status=BatchDocumentStatus.PENDING,
        selected_file_ids=[str(uuid4())],
        files_read=None,
        skip_reason=None,
        result_files=None,
        output_status=None,
        output_branches=None,
        review_session_ids=None,
        processing_time_ms=None,
        processed_at=None,
        error_message=None,
    )
    batch.documents = [doc]
    flow_def = {
        "version": "1.1",
        "entry_node_id": "n1",
        "nodes": [
            {
                "id": "n1",
                "type": "task_input",
                "position": {"x": 0, "y": 0},
                "data": {"agent_id": "task_input", "task_instructions": "Extract"},
            },
            {
                "id": "n2",
                "type": "agent",
                "position": {"x": 200, "y": 0},
                "data": {"agent_id": "gene", "step_goal": "Extract genes"},
            },
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    flow = SimpleNamespace(
        id=uuid4(),
        name="Batch Flow",
        flow_definition=flow_def,
        execution_spec=None,
    )

    class _FakeDB:
        def get(self, model, identifier):
            if model is batch_processor.Batch:
                return batch
            if model is batch_processor.BatchDocument and identifier == doc.id:
                return doc
            return None

        def refresh(self, *_a, **_kw):
            pass

        def commit(self):
            pass

        def rollback(self):
            pass

        def execute(self, *_a, **_kw):
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: []),
                all=lambda: [],
                scalar_one_or_none=lambda: None,
                rowcount=1,
            )

        def close(self):
            pass

    monkeypatch.setattr(
        batch_processor,
        "_resolve_batch_document_reading_scope",
        lambda _db, _b, d: (
            "paper.pdf",
            SelectedFilesScope(str(d.document_id), frozenset(d.selected_file_ids)),
        ),
    )
    monkeypatch.setattr(
        batch_processor.BatchService,
        "recompute_batch_counters",
        lambda _self, _batch: None,
    )
    monkeypatch.setattr(
        batch_processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )
    monkeypatch.setattr(
        batch_processor,
        "inaccessible_flow_agent_keys",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        batch_processor,
        "_validate_file_ownership",
        lambda *_a, **_kw: True,
    )

    with batch_processor.document_cancellation_scope():
        with pytest.raises(batch_processor.BatchFlowExecutionError):
            batch_processor._process_single_document(
                batch_id=batch.id,
                batch_doc_id=doc.id,
                flow=flow,
                cognito_sub="user-7",
                stop_signal=batch_processor._BatchStopSignal(batch.id),
                session_factory=lambda: _FakeDB(),
            )

    assert doc.status == BatchDocumentStatus.FAILED
    assert "$15.00 USD" in (doc.error_message or "")
    assert "preserved" in (doc.error_message or "")
    assert doc.result_files is not None and any(
        rf.get("file_id") == "file-saved-99" for rf in doc.result_files
    )
    assert doc.review_session_ids == ["rev-session-42"]


@pytest.mark.asyncio
async def test_track_current_task_is_refcounted_across_nested_scopes():
    budget = PaperRunBudget(max_wall_seconds=3600.0, max_cost_usd=None, run_kind="chat")
    task = asyncio.current_task()
    assert task is not None

    with budget.track_current_task():
        assert budget._task_refcounts.get(task) == 1
        with budget.track_current_task():
            assert budget._task_refcounts.get(task) == 2
        # Exiting inner scope must NOT drop the outer tracked task
        assert budget._task_refcounts.get(task) == 1
    assert task not in budget._task_refcounts


@pytest.mark.asyncio
async def test_closed_budget_never_trips_or_reports_sentry_and_quick_check_skips_failure_report(
    monkeypatch,
):
    from src.lib.validation_review import quick_check

    sentry_reports: list[dict] = []
    monkeypatch.setattr(
        budget_module,
        "report_runtime_exception",
        lambda exc, **kw: sentry_reports.append({"exc": exc, **kw}) or True,
    )
    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.01",
        output_price_per_token="0.01",
    )
    budget = PaperRunBudget(
        max_wall_seconds=1.0,
        max_cost_usd=Decimal("0.50"),
        run_kind="flow",
        pricing_snapshot=snapshot,
    )
    budget.close()
    assert budget.trip_wall_clock_if_expired() is None
    budget.record_usage(
        request_id="post-close-1",
        provider="openai",
        model="gpt-test",
        token_usage=TokenUsage(input_tokens=500, output_tokens=500, total_tokens=1000),
    )
    assert not budget.is_exceeded
    assert sentry_reports == []

    # quick_check._observe treats PaperRunBudgetExceededError as cancelled (no _report_failure)
    reported_failures: list[str] = []
    cancelled_packets: list[str] = []
    monkeypatch.setattr(quick_check, "_report_failure", reported_failures.append)
    monkeypatch.setattr(quick_check, "_log_cancelled", cancelled_packets.append)
    monkeypatch.setattr(
        quick_check,
        "_prepare",
        lambda *_a, **_kw: (
            _ for _ in ()
        ).throw(
            PaperRunBudgetExceededError(
                limit_type="wall_clock",
                limit=3600.0,
                observed=3601.0,
                run_kind="chat",
            )
        ),
    )
    await quick_check._observe(SimpleNamespace(episode_id="ep-1"), "pkt-1", SimpleNamespace())
    assert reported_failures == []
    assert cancelled_packets == ["pkt-1"]


@pytest.mark.asyncio
async def test_sdk_producer_terminates_without_hang_when_budget_already_tripped(monkeypatch):
    monkeypatch.setattr(budget_module, "report_runtime_exception", lambda *a, **kw: True)
    monkeypatch.setattr(runner_module, "get_langfuse", lambda: None)

    class _FakeStreamingResult:
        is_complete = False

        def cancel(self):
            self.is_complete = True

        async def stream_events(self):
            if False:  # pragma: no cover
                yield None

    monkeypatch.setattr(
        runner_module.Runner,
        "run_streamed",
        lambda *_a, **_kw: _FakeStreamingResult(),
    )

    budget = PaperRunBudget(max_wall_seconds=0.0, max_cost_usd=None, run_kind="chat")
    with pytest.raises(PaperRunBudgetExceededError):
        budget.check_before_admit()

    with paper_run_budget_scope(budget):
        events = await asyncio.wait_for(
            _collect_async_gen(
                runner_module.run_agent_streamed(
                    context_messages=[{"role": "user", "content": "Extract"}],
                    user_id="user-1",
                    session_id="sess-pretripped",
                    agent=SimpleNamespace(
                        name="supervisor",
                        model="gpt-test",
                        tools=[],
                        handoffs=[],
                    ),
                )
            ),
            timeout=2.0,
        )

    event_types = [e.get("type") for e in events]
    assert "RUN_ERROR" in event_types
    assert "RUN_FINISHED" not in event_types
    run_error = next(e for e in events if e.get("type") == "RUN_ERROR")
    assert run_error["data"]["error_type"] == "PaperRunBudgetExceededError"


async def _collect_async_gen(gen):
    return [item async for item in gen]


def test_pricing_imports_are_lazy_for_isolated_package_venvs():
    """Isolated package venvs without agr_cost_pricing must import cleanly."""
    script = """
import importlib
import importlib.abc
import sys


class _BlockAgrCostPricing(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "agr_cost_pricing" or fullname.startswith("agr_cost_pricing."):
            raise ModuleNotFoundError(
                f"No module named '{fullname}'",
                name=fullname,
            )
        return None


sys.meta_path.insert(0, _BlockAgrCostPricing())

for module_name in (
    "src.lib.openai_agents.paper_run_budget",
    "src.lib.domain_packs.validator_dispatch",
    "agr_ai_curation_alliance.tools.agr_curation",
):
    importlib.import_module(module_name)

assert "agr_cost_pricing" not in sys.modules
assert "src.lib.cost_ledger.pricing" not in sys.modules
"""
    from pathlib import Path

    alliance_src = str(
        Path(__file__).resolve().parents[5] / "packages" / "alliance" / "python" / "src"
    )
    pythonpath_entries = [entry for entry in sys.path if entry]
    if alliance_src not in pythonpath_entries:
        pythonpath_entries.append(alliance_src)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Expected clean import without agr_cost_pricing.\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )

    # When agr_cost_pricing is installed (backend runtime), lazy pricing wrappers
    # resolve and operate identically to the underlying functions.
    snapshot = _synthetic_pricing_snapshot(
        input_price_per_token="0.001",
        output_price_per_token="0.002",
    )
    matched = budget_module.matching_definition(
        snapshot["providers"]["openai"],
        "gpt-test",
        "2026-01-01T00:00:00Z",
    )
    assert matched is not None
    assert matched["id"] == "openai:gpt-test"

    valuation = budget_module.value_usage(
        TokenUsage(
            input_tokens=1000,
            output_tokens=500,
            total_tokens=1500,
            cache_read_tokens=0,
            cache_write_tokens=0,
            reasoning_tokens=0,
        ),
        provider="openai",
        model="gpt-test",
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        snapshot=snapshot,
    )
    assert Decimal(str(valuation["cost"])) == Decimal("2.000")
    assert budget_module.load_snapshot(None, None) is None
