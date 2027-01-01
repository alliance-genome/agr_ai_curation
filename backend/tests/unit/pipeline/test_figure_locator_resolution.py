"""Unit tests for ingestion-time figure locator resolution."""

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents import Agent, Model, ModelSettings

from src.lib.config import models_loader
from src.lib.document_sources.figure_metadata import PROVIDER_FIGURE_METADATA_SECTION
from src.lib.document_sources.figure_metadata import (
    append_provider_figure_metadata_markdown,
    provider_figure_semantic_ranges,
)
from src.lib.openai_agents.evidence_spans import build_evidence_spans
from src.lib.openai_agents.tools.record_evidence import (
    _resolve_stored_figure_reference,
)
from src.lib.pipeline import figure_locator_resolution as locator
from src.lib.pipeline.chunk import chunk_parsed_document
from src.lib.pipeline.pdfx_parser import markdown_to_pipeline_elements
from src.models.chunk import (
    ChunkMetadata,
    DocumentChunk,
    ElementType,
    FigureLocatorResolution,
    ProviderFigureReference,
)
from src.models.strategy import ChunkingStrategy


_CORPUS_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "figure_locator"
    / "semantic_cases.json"
)
_SEMANTIC_CASES = json.loads(_CORPUS_PATH.read_text(encoding="utf-8"))


def _chunk(
    chunk_id: str,
    content: str,
    *,
    parent_section: str | None = "Results",
    subsection: str | None = None,
    section_path: list[str] | None = None,
    element_type: ElementType = ElementType.NARRATIVE_TEXT,
) -> DocumentChunk:
    return DocumentChunk(
        id=chunk_id,
        document_id="doc-1",
        chunk_index=int(chunk_id.rsplit("-", 1)[-1]),
        content=content,
        element_type=element_type,
        page_number=None,
        parent_section=parent_section,
        subsection=subsection,
        section_path=section_path,
        is_top_level=None,
        metadata=ChunkMetadata(
            character_count=len(content),
            word_count=len(content.split()),
            section_path=section_path,
            figure_locator_resolution=None,
            provider_figure_reference=None,
        ),
    )


def _resolution_for(chunk: DocumentChunk) -> FigureLocatorResolution:
    resolution = chunk.metadata.figure_locator_resolution
    assert resolution is not None
    return resolution


def _provider_reference_for(chunk: DocumentChunk) -> ProviderFigureReference:
    reference = chunk.metadata.provider_figure_reference
    assert reference is not None
    return reference


@pytest.fixture(scope="module", autouse=True)
def shipped_model_catalog():
    # A worker may already have loaded a catalog from another test's package.
    models_loader.load_models(
        models_path=Path(__file__).resolve().parents[4] / "packages/core/config/models.yaml",
        force_reload=True,
    )
    yield
    models_loader.reset_cache()


@pytest.fixture(autouse=True)
def figure_locator_env(monkeypatch):
    monkeypatch.setenv("FIGURE_LOCATOR_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("FIGURE_LOCATOR_LLM_REASONING", "low")
    monkeypatch.delenv("FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("LLM_DISABLED_PROVIDERS", "")


@pytest.fixture
def contract_runner(monkeypatch):
    from src.lib.openai_agents import runner as agent_runner

    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES", "1")
    monkeypatch.setattr("src.lib.openai_agents.config.get_model_for_agent", lambda _: "test-model")
    monkeypatch.setattr(
        "src.lib.openai_agents.config.build_model_settings",
        lambda *args, **kwargs: ModelSettings(),
    )
    monkeypatch.setattr(locator, "gen_ai_invoke_agent_span", lambda **kwargs: nullcontext(None))
    telemetry = MagicMock()
    monkeypatch.setattr(locator, "set_redacted_ai_span_data", telemetry)
    runner = AsyncMock()
    monkeypatch.setattr(agent_runner, "run_agent_with_owned_openai_resources", runner)
    return runner, telemetry


@pytest.fixture
def contract_reports(monkeypatch):
    reports = MagicMock(return_value=True)
    monkeypatch.setattr(locator, "report_payload_contract_violation", reports)
    return reports


def _retry_counts(telemetry):
    return [
        call.args[2]
        for call in telemetry.call_args_list
        if call.args[1] == "ai_curation.validation.retry_count"
    ]


def _batch_result(ids):
    return SimpleNamespace(final_output=locator.FigureLocatorBatchOutput(
        candidates=[locator.FigureLocatorCandidateOutput(candidate_id=value) for value in ids]
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_ids", [[], ["c0", "c0"], ["unexpected-chunk"]])
async def test_contract_correction_recovers_only_invalid_batch(
    contract_runner, contract_reports, invalid_ids, monkeypatch
):
    runner, telemetry = contract_runner
    first = _chunk("chunk-0", "Figure 1 shows signal.")
    second = _chunk("chunk-1", "Figure 2 shows signal.")
    batches = [[(first, first.content)], [(second, second.content)]]
    monkeypatch.setattr(locator, "_batch_candidates", lambda *a, **k: batches)
    instructions = []

    async def run(agent, prompt, **kwargs):
        instructions.append(agent.instructions)
        return [_batch_result(invalid_ids), _batch_result(["c0"]), _batch_result(["c0"])][len(instructions) - 1]

    runner.side_effect = run
    assert await locator.resolve_figure_locators([first, second]) == [first, second]
    assert runner.await_count == 3
    assert runner.await_args_list[0].args[1] == runner.await_args_list[1].args[1]
    assert runner.await_args_list[2].args[1] != runner.await_args_list[1].args[1]
    assert "Correction required" not in instructions[0]
    assert "Correction required" in instructions[1]
    assert "Correction required" not in instructions[2]
    statuses = [call.args[2] for call in telemetry.call_args_list if call.args[1] == "ai_curation.validation.status"]
    assert statuses == ["retrying", "accepted", "accepted"]
    # The span keeps the correction visible; a recovered batch is not a failure.
    assert _retry_counts(telemetry) == [1, 0]
    contract_reports.assert_not_called()


@pytest.mark.asyncio
async def test_default_contract_budget_recovers_on_third_attempt(contract_runner, monkeypatch):
    runner, _ = contract_runner
    monkeypatch.delenv("FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES", raising=False)
    runner.side_effect = [_batch_result([]), _batch_result([]), _batch_result(["c0"])]
    chunk = _chunk("chunk-0", "Figure 1 shows signal.")
    await locator.resolve_figure_locators([chunk])
    assert runner.await_count == 3
    assert _resolution_for(chunk).status == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 1, 2])
async def test_contract_correction_exhaustion_fails_closed(
    contract_runner, contract_reports, monkeypatch, retries
):
    runner, telemetry = contract_runner
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES", str(retries))
    runner.return_value = _batch_result([])
    chunk = _chunk("chunk-0", "Figure 1 shows signal.")
    with pytest.raises(ValueError, match="exact candidate_id batch contract") as raised:
        await locator.resolve_figure_locators([chunk])
    assert runner.await_count == retries + 1
    assert chunk.metadata.figure_locator_resolution is None
    # Outer pipeline failure capture must not duplicate the contract report.
    assert getattr(raised.value, "_ai_curation_sentry_captured", False) is True
    statuses = [call.args[2] for call in telemetry.call_args_list if call.args[1] == "ai_curation.validation.status"]
    assert statuses == ["retrying"] * retries + ["error"]
    assert _retry_counts(telemetry) == [retries]

    contract_reports.assert_called_once()
    violation = contract_reports.call_args.args[0]
    kwargs = contract_reports.call_args.kwargs
    assert violation.category == "contract_serialization_failure"
    assert violation.component == "figure_locator"
    assert violation.setting == "FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES"
    assert (violation.measured, violation.limit) == (retries, retries)
    assert "Figure 1 shows signal." not in violation.message
    assert kwargs["phase"] == "figure_locator_resolution"
    assert kwargs["agent"] == "figure_locator_classifier"
    assert kwargs["correlation"]["document_id"] == "doc-1"
    assert kwargs["correlation"]["contract_retries"] == retries
    assert kwargs["correlation"]["candidate_count"] == 1


@pytest.mark.asyncio
async def test_contract_retry_does_not_retry_provider_failure(
    contract_runner, contract_reports
):
    runner, _ = contract_runner
    runner.side_effect = RuntimeError("provider unavailable")
    with pytest.raises(RuntimeError, match="provider unavailable"):
        await locator.resolve_figure_locators([_chunk("chunk-0", "Figure 1 shows signal.")])
    assert runner.await_count == 1
    contract_reports.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_input_ids_fail_before_model_call(contract_runner):
    runner, _ = contract_runner
    chunk = _chunk("chunk-0", "Figure 1 shows signal.")
    with pytest.raises(ValueError, match="input contains duplicate"):
        await locator.resolve_figure_locators([chunk, chunk])
    runner.assert_not_awaited()


def test_candidate_regex_only_selects_broad_locator_anchors() -> None:
    assert locator.is_figure_locator_candidate("As shown in Fig. 1A, signal rose.")
    assert locator.is_figure_locator_candidate("See panels A and B.")
    assert not locator.is_figure_locator_candidate("Configuration was unchanged.")
    assert not locator.is_figure_locator_candidate("Ordinary result text.")


@pytest.mark.parametrize(
    ("raw_label", "expected"),
    [
        ("Supplementary Figure 1", ("figure", "1", [], True)),
        ("Supp Fig. 1C", ("figure", "1", ["C"], True)),
        ("Supplemental Fig. S1C", ("figure", "S1", ["C"], True)),
        ("Supp. Table 2", ("table", "2", [], True)),
        ("Fig. 1C", ("figure", "1", ["C"], False)),
    ],
)
def test_structured_reference_preserves_supplementary_qualifier(raw_label, expected) -> None:
    assert (
        locator._parse_structured_reference(
            raw_label,
            default_kind="figure",
        )
        == expected
    )


@pytest.mark.parametrize(
    "case",
    _SEMANTIC_CASES,
    ids=[case["id"] for case in _SEMANTIC_CASES],
)
@pytest.mark.asyncio
async def test_semantic_adversarial_corpus(case, monkeypatch) -> None:
    chunk = _chunk("chunk-0", case["text"])
    classifier = AsyncMock(
        return_value=locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c0",
                    mentions=[
                        # canonical_reference in the corpus is the stored
                        # annotation value; the application derives it.
                        locator.FigureLocatorMentionOutput.model_validate(
                            {
                                key: value
                                for key, value in mention.items()
                                if key != "canonical_reference"
                            }
                        )
                        for mention in case["classifier_mentions"]
                    ],
                )
            ]
        )
    )
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)

    await locator.resolve_figure_locators([chunk])

    selected = locator.is_figure_locator_candidate(case["text"])
    assert selected is case["expected_candidate"]
    resolution = chunk.metadata.figure_locator_resolution
    if not selected:
        classifier.assert_not_awaited()
        assert resolution is None
    else:
        classifier.assert_awaited_once()
        assert resolution is not None
        assert resolution.status == case["expected_resolution_status"]
        actual_annotations = [
            {
                "text": annotation.text,
                "cardinality": annotation.cardinality,
                "canonical_reference": annotation.canonical_reference,
            }
            for annotation in resolution.annotations
        ]
        assert actual_annotations == case["expected_annotations"]
        assert all(
            chunk.content[annotation.char_start : annotation.char_end]
            == annotation.text
            for annotation in resolution.annotations
        )

    stored_chunk = chunk.model_dump(mode="json")
    stored_chunk["text"] = chunk.content
    spans = build_evidence_spans(chunk_id=chunk.id, chunk_text=chunk.content)
    for expected in case["expected_span_results"]:
        result = _resolve_stored_figure_reference(
            stored_chunk,
            spans[expected["span_index"]],
        )
        assert result.reference == expected["reference"]
        assert result.blocked is expected["blocked"]


@pytest.mark.asyncio
async def test_selected_chunks_are_classified_once_as_a_batch(monkeypatch) -> None:
    chunks = [
        _chunk("chunk-0", "Fig. 1A shows signal."),
        _chunk("chunk-1", "Ordinary result text."),
        _chunk("chunk-2", "Table 2 reports measurements."),
    ]
    classifier = AsyncMock(
        return_value=locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c0",
                    mentions=[
                        locator.FigureLocatorMentionOutput(
                            text="Fig. 1A",
                            cardinality="single",
                            kind="figure",
                            number="1",
                            panels=["A"],
                        )
                    ],
                ),
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c1",
                    mentions=[
                        locator.FigureLocatorMentionOutput(
                            text="Table 2",
                            cardinality="single",
                            kind="table",
                            number="2",
                        )
                    ],
                ),
            ]
        )
    )
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)

    result = await locator.resolve_figure_locators(chunks)

    assert result is chunks
    classifier.assert_awaited_once()
    assert classifier.await_args is not None
    classified_chunks = [chunk.id for chunk, _ in classifier.await_args.args[0]]
    assert classified_chunks == ["chunk-0", "chunk-2"]
    assert chunks[1].metadata.figure_locator_resolution is None
    annotation = _resolution_for(chunks[0]).annotations[0]
    assert chunks[0].content[annotation.char_start : annotation.char_end] == "Fig. 1A"
    assert annotation.canonical_reference == "Figure 1A"


@pytest.mark.asyncio
async def test_selected_chunks_split_at_configured_prompt_char_budget(
    monkeypatch,
) -> None:
    chunks = [
        _chunk("chunk-0", "Figure 1 shows " + ("signal " * 20)),
        _chunk("chunk-1", "Figure 2 shows " + ("signal " * 20)),
    ]
    single_prompt_limit = max(
        len(locator._classifier_prompt(((chunk, chunk.content),)))
        for chunk in chunks
    )
    monkeypatch.setenv(
        "FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS",
        str(single_prompt_limit),
    )
    classified_batches: list[list[str]] = []

    async def classifier(candidates, **_kwargs):
        classified_batches.append([chunk.id for chunk, _text in candidates])
        return locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id=f"c{position}",
                    mentions=[],
                )
                for position in range(len(candidates))
            ]
        )

    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)

    await locator.resolve_figure_locators(chunks)

    assert classified_batches == [["chunk-0"], ["chunk-1"]]


@pytest.mark.asyncio
async def test_parallel_batches_keep_chunk_order_and_annotations(monkeypatch):
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY", "2")
    chunks = [_chunk(f"chunk-{i}", f"Figure {i}") for i in range(4)]
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS", str(
        len(locator._classifier_prompt([(chunks[0], chunks[0].content)]))
    ))
    last_started = asyncio.Event()
    finished = []
    active = peak = 0

    async def classifier(batch, **_kwargs):
        nonlocal active, peak
        ((chunk, text),) = batch
        active += 1
        peak = max(peak, active)
        if chunk is chunks[0]:
            await last_started.wait()
        if chunk is chunks[-1]:
            last_started.set()
        finished.append(chunk.chunk_index)
        active -= 1
        return locator.FigureLocatorBatchOutput(candidates=[
            locator.FigureLocatorCandidateOutput(candidate_id="c0", mentions=[
                locator.FigureLocatorMentionOutput(
                    text=text, cardinality="single", kind="figure", number=str(chunk.chunk_index),
                ),
            ]),
        ])

    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)
    counts = []
    result = await asyncio.wait_for(
        locator.resolve_figure_locators(chunks, record_batch_count=counts.append), timeout=5,
    )
    assert counts == [4]
    assert peak == 2
    assert finished == [1, 2, 3, 0]
    assert result is chunks
    assert [_resolution_for(chunk).annotations[0].canonical_reference for chunk in result] == [
        "Figure 0", "Figure 1", "Figure 2", "Figure 3",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_loop", [False, True])
async def test_imports_share_classifier_capacity(monkeypatch, separate_loop):
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY", "1")
    owner_loop = asyncio.get_running_loop()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    started = []

    async def classifier(batch, **_kwargs):
        chunk = batch[0][0]
        started.append(chunk.id)
        if chunk.id == "chunk-1":
            first_started.set()
            await release_first.wait()
        return _batch_result(["c0"]).final_output

    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)
    first = asyncio.create_task(locator.resolve_figure_locators([_chunk("chunk-1", "Figure 1")]))
    await asyncio.wait_for(first_started.wait(), timeout=5)

    async def second_import():
        second = asyncio.create_task(locator.resolve_figure_locators([_chunk("chunk-2", "Figure 2")]))
        try:
            # Dispatch the import, then give its classifier worker a turn to acquire a slot.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert started == ["chunk-1"]
        finally:
            owner_loop.call_soon_threadsafe(release_first.set)
        await second

    if separate_loop:
        await asyncio.wait_for(asyncio.to_thread(asyncio.run, second_import()), timeout=5)
    else:
        await asyncio.wait_for(second_import(), timeout=5)
    await first
    assert started == ["chunk-1", "chunk-2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("permit_granted", [False, True])
async def test_cancelling_waiter_releases_exactly_one_slot(permit_granted):
    slots = locator._ClassifierSlots()
    entered = asyncio.Event()

    async def waiting_import():
        entered.set()
        async with slots.slot(1):
            pytest.fail("Cancelled import started a classifier")

    async with slots.slot(1):
        waiter = asyncio.create_task(waiting_import())
        await entered.wait()
        if not permit_granted:
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
    if permit_granted:
        # The releasing task has granted the permit, but the waiter has not resumed.
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    async with asyncio.timeout(5), slots.slot(1):
        another = asyncio.create_task(waiting_import())
        await asyncio.sleep(0)
        assert not another.done()
        another.cancel()
        with pytest.raises(asyncio.CancelledError):
            await another


@pytest.mark.asyncio
async def test_exhausted_batch_cancels_and_drains_siblings(contract_runner, contract_reports, monkeypatch):
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY", "2")
    chunks = [_chunk(f"chunk-{i}", f"Figure {i}") for i in range(3)]
    monkeypatch.setattr(locator, "_batch_candidates", lambda candidates, **kw: [[c] for c in candidates])
    sibling_started = asyncio.Event()
    sibling_drained = asyncio.Event()
    runner, _ = contract_runner

    async def run(agent, prompt, **_kwargs):
        if "Figure 0" in prompt:
            await sibling_started.wait()
            return _batch_result([])
        assert "Figure 1" in prompt
        sibling_started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            sibling_drained.set()

    runner.side_effect = run
    counts = []
    with pytest.raises(ValueError, match="exact candidate_id batch contract") as raised:
        await asyncio.wait_for(locator.resolve_figure_locators(chunks, record_batch_count=counts.append), 5)
    assert counts == [3]
    assert sibling_drained.is_set()
    assert runner.await_count == 3  # Two attempts on the failed batch and one cancelled sibling.
    assert getattr(raised.value, "_ai_curation_sentry_captured", False)
    contract_reports.assert_called_once()

    # The next import can acquire both released slots.
    runner.side_effect = None
    runner.return_value = _batch_result(["c0"])
    await asyncio.wait_for(locator.resolve_figure_locators(chunks), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["native", "compatible"])
async def test_fatal_batch_waits_for_sibling_already_closing_its_client(monkeypatch, native):
    from src.lib.openai_agents import runner

    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY", "2")
    chunks = [_chunk(f"chunk-{i}", f"Figure {i}") for i in range(2)]
    monkeypatch.setattr(locator, "_batch_candidates", lambda candidates, **kw: [[c] for c in candidates])
    closing = asyncio.Event()
    release_close = asyncio.Event()
    closed = asyncio.Event()
    failure = RuntimeError("classifier failed")

    if native:
        model = "test-model"

        def resources():
            client = AsyncMock()
            provider = SimpleNamespace(client=client, aclose=AsyncMock())
            return runner.OwnedOpenAIResources(client=client, provider=provider)

        monkeypatch.setattr(runner, "_build_owned_openai_resources", resources)
    else:
        source = MagicMock()
        source.copy.side_effect = lambda **kwargs: AsyncMock()
        model = runner.OpenAIChatCompletionsModel(model="test-model", openai_client=source)
        monkeypatch.setattr(runner, "DefaultAsyncHttpx2Client", MagicMock())

    monkeypatch.setattr("src.lib.openai_agents.config.get_model_for_agent", lambda _: model)

    async def finish_close():
        closing.set()
        await release_close.wait()
        closed.set()

    async def run(agent, prompt, *, run_config, **kwargs):
        if "Figure 0" in prompt:
            await closing.wait()
            # The worker requests sibling cancellation before its done callbacks run.
            asyncio.current_task().add_done_callback(lambda _: release_close.set())
            raise failure
        client = run_config.model_provider.client if native else agent.model._get_client()
        client.close.side_effect = finish_close
        return _batch_result(["c0"])

    monkeypatch.setattr(runner.Runner, "run", run)
    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(locator.resolve_figure_locators(chunks), timeout=5)
    assert raised.value is failure
    assert closed.is_set()


@pytest.mark.asyncio
async def test_no_candidates_records_zero_batches(monkeypatch):
    classifier = AsyncMock()
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)
    counts = []
    await locator.resolve_figure_locators([_chunk("chunk-0", "Plain text.")], record_batch_count=counts.append)
    assert counts == [0]
    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversized_single_candidate_fails_without_truncation(
    monkeypatch,
) -> None:
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS", "1")
    classifier = AsyncMock()
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)

    with pytest.raises(ValueError, match="candidate exceeds"):
        await locator.resolve_figure_locators(
            [_chunk("chunk-0", "Figure 1 shows signal.")]
        )

    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_classifier_failure_propagates(monkeypatch) -> None:
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(side_effect=RuntimeError("provider unavailable")),
    )

    with pytest.raises(RuntimeError, match="provider unavailable"):
        await locator.resolve_figure_locators(
            [_chunk("chunk-0", "Figure 1 shows signal.")]
        )


@pytest.mark.parametrize(
    "candidate_ids",
    [[], ["c0", "c0"], ["unexpected-chunk"]],
    ids=["missing", "duplicate", "unexpected"],
)
@pytest.mark.asyncio
async def test_invalid_candidate_ids_violate_batch_contract(
    monkeypatch,
    candidate_ids,
) -> None:
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id=candidate_id,
                        mentions=[],
                    )
                    for candidate_id in candidate_ids
                ]
            )
        ),
    )

    with pytest.raises(ValueError, match="exact candidate_id batch contract"):
        await locator.resolve_figure_locators(
            [_chunk("chunk-0", "Figure 1 shows signal.")]
        )


@pytest.mark.asyncio
async def test_multi_panel_shorthand_is_stored_without_singleton(monkeypatch) -> None:
    chunk = _chunk("chunk-0", "Fig. 1A,B shows two panels.")
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                text="Fig. 1A,B",
                                cardinality="multiple",
                                kind="figure",
                                number="1",
                                panels=["A", "B"],
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators([chunk])

    annotation = _resolution_for(chunk).annotations[0]
    assert annotation.cardinality == "multiple"
    assert annotation.canonical_reference is None


@pytest.mark.asyncio
async def test_singleton_canonical_is_normalized_from_structured_panel(monkeypatch) -> None:
    chunk = _chunk("chunk-0", "Fig. 1A shows signal.")
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                text="Fig. 1A",
                                cardinality="single",
                                kind="figure",
                                number="1",
                                panels=["A"],
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators([chunk])

    annotation = _resolution_for(chunk).annotations[0]
    assert annotation.canonical_reference == "Figure 1A"


@pytest.mark.asyncio
async def test_panel_only_singleton_without_figure_number_preserves_judgment_without_link(
    monkeypatch,
) -> None:
    chunk = _chunk("chunk-0", "Figure 5. (D) Representative image.")
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                text="(D)",
                                cardinality="single",
                                kind="figure",
                                number=None,
                                panels=["D"],
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators([chunk])

    annotation = _resolution_for(chunk).annotations[0]
    assert annotation.cardinality == "single"
    assert annotation.canonical_reference is None
    stored = DocumentChunk.model_validate_json(chunk.model_dump_json())
    assert _resolution_for(stored).annotations[0] == annotation
    span = next(
        span for span in build_evidence_spans(chunk_id=stored.id, chunk_text=stored.content)
        if span.char_start < annotation.char_end and annotation.char_start < span.char_end
    )
    link = _resolve_stored_figure_reference(
        {"text": stored.content, "metadata": stored.metadata.model_dump(mode="json")}, span
    )
    assert link.reference is None
    assert link.blocked is True
    assert _resolution_for(stored).annotations[0].cardinality == "single"


@pytest.mark.asyncio
async def test_malformed_singleton_number_preserves_judgment_without_link(monkeypatch) -> None:
    chunk = _chunk("chunk-0", "Figures 2-4 summarize the experiments.")
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                text="Figures 2-4",
                                cardinality="single",
                                kind="figure",
                                number="2-4",
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators([chunk])

    annotation = _resolution_for(chunk).annotations[0]
    assert annotation.cardinality == "single"
    assert annotation.canonical_reference is None
    stored = DocumentChunk.model_validate_json(chunk.model_dump_json())
    assert _resolution_for(stored).annotations[0] == annotation
    span = next(
        span for span in build_evidence_spans(chunk_id=stored.id, chunk_text=stored.content)
        if span.char_start < annotation.char_end and annotation.char_start < span.char_end
    )
    link = _resolve_stored_figure_reference(
        {"text": stored.content, "metadata": stored.metadata.model_dump(mode="json")}, span
    )
    assert link.reference is None
    assert link.blocked is True
    assert _resolution_for(stored).annotations[0].cardinality == "single"


@pytest.mark.parametrize(
    ("source", "mention_text"),
    [
        ("Fig. 1 appears before Fig. 1.", "Fig. 1"),
        ("Figure 1 shows the result.", "Fig. 1"),
    ],
    ids=["non_unique", "not_verbatim"],
)
@pytest.mark.asyncio
async def test_invalid_verbatim_grounding_marks_candidate_uncertain(
    monkeypatch,
    source,
    mention_text,
) -> None:
    chunk = _chunk("chunk-0", source)
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                text=mention_text,
                                cardinality="single",
                                kind="figure",
                                number="1",
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators([chunk])

    resolution = _resolution_for(chunk)
    assert resolution.status == "uncertain"
    assert resolution.annotations == []


@pytest.mark.asyncio
async def test_provider_caption_without_anchor_is_selected_and_structured(monkeypatch) -> None:
    chunk = _chunk(
        "chunk-0",
        "Provider Figure: Figure 1\nFigure label: Figure 1\nLegend:\nSignal expands.",
        parent_section=None,
        section_path=[
            PROVIDER_FIGURE_METADATA_SECTION,
            "Provider Figure: Figure 1",
        ],
        element_type=ElementType.TITLE,
    )
    classifier = AsyncMock(
        return_value=locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c0",
                    mentions=[],
                )
            ]
        )
    )
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)

    await locator.resolve_figure_locators(
        [chunk],
        provider_figure_metadata=(
            {
                "figure_index": 0,
                "figure_label": "Figure 1",
                "figure_number": "1",
                "caption_text": "Signal expands.",
            },
        ),
    )

    assert classifier.await_count == 1
    assert classifier.await_args is not None
    assert classifier.await_args.args[0][0][1] == "Signal expands."
    provider = _provider_reference_for(chunk)
    assert provider.status == "single"
    assert provider.raw_label == "Figure 1"
    assert provider.raw_number == "1"
    assert provider.canonical_reference == "Figure 1"
    assert _resolution_for(chunk).status == "resolved"


@pytest.mark.asyncio
async def test_provider_mention_offsets_ignore_repeated_wrapper_label(
    monkeypatch,
) -> None:
    content = (
        "Provider Figure: Figure 1\n"
        "Figure label: Figure 1\n"
        "Legend:\n"
        "Figure 1. Signal expands."
    )
    chunk = _chunk(
        "chunk-0",
        content,
        parent_section=None,
        section_path=[
            PROVIDER_FIGURE_METADATA_SECTION,
            "Provider Figure: Figure 1",
        ],
        element_type=ElementType.TITLE,
    )
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                text="Figure 1",
                                cardinality="single",
                                kind="figure",
                                number="1",
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators(
        [chunk],
        provider_figure_metadata=(
            {
                "figure_label": "Figure 1",
                "figure_number": "1",
                "caption_text": "Figure 1. Signal expands.",
            },
        ),
    )

    resolution = _resolution_for(chunk)
    assert resolution.status == "resolved"
    annotation = resolution.annotations[0]
    assert annotation.char_start == content.rindex("Figure 1")
    assert content[annotation.char_start : annotation.char_end] == "Figure 1"


@pytest.mark.asyncio
async def test_provider_label_number_conflict_is_explicit(monkeypatch) -> None:
    chunk = _chunk(
        "chunk-0",
        "Provider Figure: Figure 1\nLegend:\nSignal expands.",
        parent_section=PROVIDER_FIGURE_METADATA_SECTION,
        subsection="Provider Figure: Figure 1",
        element_type=ElementType.TITLE,
    )
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators(
        [chunk],
        provider_figure_metadata=(
            {
                "figure_label": "Figure 1",
                "figure_number": "2",
                "caption_text": "Signal expands.",
            },
        ),
    )

    provider = _provider_reference_for(chunk)
    assert provider.status == "conflict"
    assert provider.canonical_reference is None


@pytest.mark.asyncio
async def test_unparsable_populated_provider_label_cannot_promote_number(
    monkeypatch,
) -> None:
    chunk = _chunk(
        "chunk-0",
        "Provider Figure: Figures 1 and 2\nLegend:\nSignal expands.",
        parent_section=PROVIDER_FIGURE_METADATA_SECTION,
        subsection="Provider Figure: Figures 1 and 2",
        element_type=ElementType.TITLE,
    )
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators(
        [chunk],
        provider_figure_metadata=(
            {
                "figure_label": "Figures 1 and 2",
                "figure_number": "1",
                "caption_text": "Signal expands.",
            },
        ),
    )

    provider = _provider_reference_for(chunk)
    assert provider.status == "invalid"
    assert provider.canonical_reference is None


@pytest.mark.asyncio
async def test_common_supplementary_continuation_label_is_structured(
    monkeypatch,
) -> None:
    chunk = _chunk(
        "chunk-0",
        "Provider Figure: Supplementary Fig. S1 (continued)\nLegend:\nSignal expands.",
        parent_section=PROVIDER_FIGURE_METADATA_SECTION,
        subsection="Provider Figure: Supplementary Fig. S1 (continued)",
        element_type=ElementType.TITLE,
    )
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators(
        [chunk],
        provider_figure_metadata=(
            {
                "figure_label": "Supplementary Fig. S1 (continued)",
                "figure_number": "S1",
                "caption_text": "Signal expands.",
            },
        ),
    )

    provider = _provider_reference_for(chunk)
    assert provider.status == "single"
    assert provider.supplemental is True
    assert provider.canonical_reference == "Supplementary Figure S1"


@pytest.mark.parametrize(
    ("source_text", "mention_kwargs", "expected_canonical"),
    [
        (
            "Mice lacking Il22ra1 were tested (Supp Fig. 1C).",
            {"text": "Supp Fig. 1C", "kind": "figure", "number": "1", "panels": ["C"], "supplemental": True},
            "Supplementary Figure 1C",
        ),
        (
            "Mice lacking Il22ra1 were tested (Supp Fig. 1C).",
            {"text": "Supp Fig. 1C", "kind": "figure", "number": "1", "panels": ["C"], "supplemental": False},
            "Figure 1C",
        ),
        (
            "See Supplementary Figure 1C for the full curve.",
            {"text": "Supplementary Figure 1C", "kind": "figure", "number": "1", "panels": ["C"], "supplemental": True},
            "Supplementary Figure 1C",
        ),
        (
            "See Supplemental Fig. S1C for controls.",
            {"text": "Supplemental Fig. S1C", "kind": "figure", "number": "S1", "panels": ["C"], "supplemental": True},
            "Supplementary Figure S1C",
        ),
        (
            "See Supp. Table 2 for primer sequences.",
            {"text": "Supp. Table 2", "kind": "table", "number": "2", "panels": [], "supplemental": True},
            "Supplementary Table 2",
        ),
        (
            "See Fig. 1C for the main result.",
            {"text": "Fig. 1C", "kind": "figure", "number": "1", "panels": ["C"], "supplemental": False},
            "Figure 1C",
        ),
    ],
    ids=[
        "supp-fig-classifier-flagged",
        "explicit-false-not-overridden-by-regex",
        "supplementary-figure",
        "supplemental-fig-s1c",
        "supp-table",
        "main-fig-1c",
    ],
)
@pytest.mark.asyncio
async def test_supplementary_figure_and_table_locators_preserve_qualifier(
    monkeypatch,
    source_text: str,
    mention_kwargs: dict,
    expected_canonical: str,
) -> None:
    chunk = _chunk("chunk-0", source_text)
    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        AsyncMock(
            return_value=locator.FigureLocatorBatchOutput(
                candidates=[
                    locator.FigureLocatorCandidateOutput(
                        candidate_id="c0",
                        mentions=[
                            locator.FigureLocatorMentionOutput(
                                cardinality="single",
                                **mention_kwargs,
                            )
                        ],
                    )
                ]
            )
        ),
    )

    await locator.resolve_figure_locators([chunk])

    annotation = _resolution_for(chunk).annotations[0]
    assert annotation.canonical_reference == expected_canonical
    assert annotation.supplemental is expected_canonical.startswith("Supplementary ")


@pytest.mark.asyncio
@pytest.mark.parametrize("historical_overlap", [False, True])
async def test_provider_reference_ranges_exclude_cross_title_overlap(
    monkeypatch, historical_overlap,
) -> None:
    first_caption = (
        "Context padding keeps the final sentence inside the configured overlap. "
        "First caption has a locator-free sentence that must not inherit the next reference."
    )
    second_caption = "Second caption has its own locator-free evidence."
    entries = (
        {
            "figure_index": 0,
            "figure_label": "Figure 1",
            "figure_number": "1",
            "caption_text": first_caption,
        },
        {
            "figure_index": 1,
            "figure_label": "Figure 2",
            "figure_number": "2",
            "caption_text": second_caption,
        },
    )
    markdown = append_provider_figure_metadata_markdown(
        "# Results\n\nNative article prose.",
        entries,
    )
    elements = markdown_to_pipeline_elements(markdown)
    chunks = await chunk_parsed_document(
        elements,
        ChunkingStrategy.get_research_strategy(),
        "doc-overlap",
    )
    second_chunk = next(chunk for chunk in chunks if "Provider Figure: Figure 2" in chunk.content)
    # New processing preserves section boundaries. Also exercise retained chunks
    # produced before that fix, whose text can contain a prior caption's tail.
    assert "must not inherit the next reference" not in second_chunk.content
    if historical_overlap:
        second_chunk.content = first_caption + "\n\n" + second_chunk.content

    captured_candidate_text: dict[str, str] = {}

    async def fake_classifier(candidates, **_kwargs):
        captured_candidate_text.update(
            {chunk.id: candidate_text for chunk, candidate_text in candidates}
        )
        return locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id=f"c{position}",
                    mentions=[],
                )
                for position in range(len(candidates))
            ]
        )

    monkeypatch.setattr(locator, "_call_figure_locator_classifier", fake_classifier)

    await locator.resolve_figure_locators(
        chunks,
        provider_figure_metadata=entries,
    )

    second_chunk = next(
        chunk
        for chunk in chunks
        if "Provider Figure: Figure 2" in chunk.content
    )
    assert "must not inherit" not in captured_candidate_text[second_chunk.id]
    provider = _provider_reference_for(second_chunk)
    assert provider.canonical_reference == "Figure 2"
    semantic_text = "\n".join(
        second_chunk.content[item.char_start : item.char_end]
        for item in provider.semantic_ranges
    )
    assert semantic_text == second_caption

    stored_chunk = second_chunk.model_dump()
    stored_chunk["text"] = stored_chunk.pop("content")
    spans = build_evidence_spans(
        chunk_id=second_chunk.id,
        chunk_text=second_chunk.content,
    )
    second_span = next(
        span for span in spans if "Second caption" in span.text
    )

    if historical_overlap:
        overlapped_span = next(span for span in spans if "must not inherit" in span.text)
        overlap_result = _resolve_stored_figure_reference(stored_chunk, overlapped_span)
        assert overlap_result.reference is None
        assert overlap_result.blocked is False
    else:
        assert all("must not inherit" not in span.text for span in spans)
    second_result = _resolve_stored_figure_reference(stored_chunk, second_span)

    assert second_result.reference == "Figure 2"
    assert second_result.blocked is False


@pytest.mark.parametrize(
    ("malformed_range", "expected_blocked"),
    [(False, False), (True, True)],
    ids=["valid_ranges", "malformed_ranges_fail_closed"],
)
def test_provider_reference_does_not_cross_final_subsection_boundary(
    malformed_range,
    expected_blocked,
) -> None:
    subsection = "Provider Figure: Figure 2"
    caption = "Current caption has locator-free evidence."
    content = (
        "carried overlap without terminal punctuation "
        f"{subsection}\nLegend:\n{caption}"
    )
    semantic_ranges = [
        {"char_start": start, "char_end": end}
        for start, end in provider_figure_semantic_ranges(content, subsection)
    ]
    if malformed_range:
        semantic_ranges[0]["char_end"] = len(content) + 1
    chunk = {
        "text": content,
        "parent_section": PROVIDER_FIGURE_METADATA_SECTION,
        "subsection": subsection,
        "metadata": {
            "figure_locator_resolution": {
                "schema_version": 1,
                "prompt_version": "figure-locator-v1",
                "model": "gpt-6.2-sol",
                "reasoning": "low",
                "status": "resolved",
                "annotations": [],
            },
            "provider_figure_reference": {
                "schema_version": 1,
                "raw_label": "Figure 2",
                "raw_number": "2",
                "status": "single",
                "kind": "figure",
                "number": "2",
                "panels": [],
                "canonical_reference": "Figure 2",
                "semantic_ranges": semantic_ranges,
            },
        },
    }
    span = build_evidence_spans(chunk_id="chunk-boundary", chunk_text=content)[0]
    assert span.char_start < content.rindex(subsection) < span.char_end

    result = _resolve_stored_figure_reference(chunk, span)

    assert result.reference is None
    assert result.blocked is expected_blocked


@pytest.mark.asyncio
async def test_gpt61_sol_high_reasoning_is_accepted_from_catalog(monkeypatch) -> None:
    monkeypatch.setenv("FIGURE_LOCATOR_LLM_REASONING", "high")
    classifier = AsyncMock(
        return_value=locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c0",
                    mentions=[],
                )
            ]
        )
    )
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)
    chunk = _chunk("chunk-0", "Figure 1 shows signal.")

    await locator.resolve_figure_locators([chunk])

    classifier.assert_awaited_once()
    assert classifier.await_args is not None
    assert classifier.await_args.kwargs["reasoning_effort"] == "high"
    assert _resolution_for(chunk).reasoning == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning", ["minimal", "xhigh"])
async def test_gpt61_sol_unoffered_reasoning_is_rejected_from_catalog(monkeypatch, reasoning) -> None:
    monkeypatch.setenv("FIGURE_LOCATOR_LLM_REASONING", reasoning)
    classifier = AsyncMock()
    monkeypatch.setattr(locator, "_call_figure_locator_classifier", classifier)
    chunk = _chunk("chunk-0", "Figure 1 shows signal.")

    with pytest.raises(ValueError, match="not supported by model 'gpt-6.2-sol'"):
        await locator.resolve_figure_locators([chunk])

    classifier.assert_not_awaited()
    assert chunk.metadata.figure_locator_resolution is None


@pytest.mark.asyncio
async def test_catalog_compatible_model_uses_its_provider_without_openai_key(
    monkeypatch,
) -> None:
    # The runner initializes SDK defaults on import. Load it with the real catalog.
    from src.lib.openai_agents import runner as agent_runner

    model_id = "catalog-gemini"
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda selected: SimpleNamespace(
            model_id=model_id,
            provider="gemini",
            supports_reasoning=True,
            supports_temperature=True,
            reasoning_options=["low", "high"],
        )
        if selected == model_id
        else None,
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda selected: SimpleNamespace(
            provider_id="gemini",
            driver="openai_compatible",
            api_key_env="GEMINI_API_KEY",
            base_url_env="GEMINI_BASE_URL",
            default_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            api_mode="chat_completions",
            supports_parallel_tool_calls=True,
        )
        if selected == "gemini"
        else None,
    )
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)

    model_object = MagicMock(spec=Model)
    compatible_provider = MagicMock()
    compatible_provider.return_value.get_model.return_value = model_object
    monkeypatch.setattr(
        "agents.OpenAIProvider",
        compatible_provider,
    )
    output = locator.FigureLocatorBatchOutput(
        candidates=[
            locator.FigureLocatorCandidateOutput(
                candidate_id="c0",
                mentions=[],
            )
        ]
    )
    runner = AsyncMock(return_value=SimpleNamespace(final_output=output))
    monkeypatch.setattr(agent_runner.Runner, "run", runner)

    result = await locator._call_figure_locator_classifier(
        [(_chunk("chunk-0", "Figure 1 shows signal."), "Figure 1 shows signal.")],
        model_name=model_id,
        reasoning_effort="high",
    )

    assert result is output
    provider_kwargs = compatible_provider.call_args.kwargs
    compatible_client = provider_kwargs["openai_client"]
    assert str(compatible_client.base_url) == (
        "https://generativelanguage.googleapis.com/v1beta/openai/"
    )
    assert compatible_client.api_key == "test-gemini-key"
    assert set(provider_kwargs) == {
        "openai_client",
        "use_responses",
        "use_responses_websocket",
        "strict_feature_validation",
    }
    assert provider_kwargs["use_responses"] is False
    assert provider_kwargs["use_responses_websocket"] is False
    assert provider_kwargs["strict_feature_validation"] is True
    compatible_provider.return_value.get_model.assert_called_once_with(model_id)
    assert model_object._agr_provider_id == "gemini"
    runner.assert_awaited_once()
    assert runner.await_args is not None
    classifier_agent = runner.await_args.args[0]
    assert isinstance(classifier_agent, Agent)
    assert classifier_agent.model is model_object


_UUID_A = "0f5c1a52-8a4e-4c1e-9d7a-1b2c3d4e5f60"
_UUID_B = "7e9d2b31-3c5f-4a2b-8e1d-6f5e4d3c2b10"


def _uuid_chunk(chunk_id: str, content: str, index: int) -> DocumentChunk:
    chunk = _chunk(f"chunk-{index}", content)
    chunk.id = chunk_id
    return chunk


def test_classifier_prompt_sends_short_candidate_ids_not_chunk_uuids() -> None:
    first = _uuid_chunk(_UUID_A, "Fig. 1A shows signal.", 0)
    second = _uuid_chunk(_UUID_B, "Table 2 reports values.", 1)

    prompt = locator._classifier_prompt(
        [(first, first.content), (second, second.content)]
    )

    payload = json.loads(prompt[len(locator._CLASSIFIER_PROMPT_PREFIX):])
    assert payload == [
        {"candidate_id": "c0", "text": first.content},
        {"candidate_id": "c1", "text": second.content},
    ]
    assert _UUID_A not in prompt
    assert _UUID_B not in prompt


def test_output_schema_has_no_canonical_reference_or_chunk_uuid() -> None:
    schema = json.dumps(locator.FigureLocatorBatchOutput.model_json_schema())

    assert "canonical_reference" not in schema
    assert "canonical_reference" not in locator._CLASSIFIER_INSTRUCTIONS
    mention_fields = set(locator.FigureLocatorMentionOutput.model_fields)
    assert mention_fields == {"text", "cardinality", "kind", "number", "panels", "supplemental"}


@pytest.mark.asyncio
async def test_short_candidate_ids_map_back_to_chunks_by_batch_order(
    contract_runner,
) -> None:
    runner, _telemetry = contract_runner
    first = _uuid_chunk(_UUID_A, "Fig. 1A shows signal.", 0)
    second = _uuid_chunk(_UUID_B, "Table 2 reports values.", 1)
    # Results may arrive in any order; each short ID resolves by input position.
    runner.return_value = SimpleNamespace(
        final_output=locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c1",
                    mentions=[
                        locator.FigureLocatorMentionOutput(
                            text="Table 2",
                            cardinality="single",
                            kind="table",
                            number="2",
                        )
                    ],
                ),
                locator.FigureLocatorCandidateOutput(
                    candidate_id="c0",
                    mentions=[
                        locator.FigureLocatorMentionOutput(
                            text="Fig. 1A",
                            cardinality="single",
                            kind="figure",
                            number="1",
                            panels=["A"],
                        )
                    ],
                ),
            ]
        )
    )

    await locator.resolve_figure_locators([first, second])

    runner.assert_awaited_once()
    first_annotation = _resolution_for(first).annotations[0]
    second_annotation = _resolution_for(second).annotations[0]
    assert first_annotation.text == "Fig. 1A"
    assert first_annotation.canonical_reference == "Figure 1A"
    assert second_annotation.text == "Table 2"
    assert second_annotation.canonical_reference == "Table 2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "returned_ids",
    [["c0"], ["c0", "c0", "c1"], ["c0", "c2"], [_UUID_A, _UUID_B], ["c00", "c1"]],
    ids=["missing", "duplicate", "out_of_range", "echoed_uuid", "non_canonical"],
)
async def test_invalid_short_candidate_ids_fail_after_contract_retries(
    contract_runner,
    monkeypatch,
    returned_ids,
) -> None:
    runner, telemetry = contract_runner
    monkeypatch.setenv("FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES", "1")
    first = _uuid_chunk(_UUID_A, "Fig. 1A shows signal.", 0)
    second = _uuid_chunk(_UUID_B, "Table 2 reports values.", 1)
    runner.return_value = _batch_result(returned_ids)

    with pytest.raises(ValueError, match="exact candidate_id batch contract"):
        await locator.resolve_figure_locators([first, second])

    assert runner.await_count == 2
    assert first.metadata.figure_locator_resolution is None
    assert second.metadata.figure_locator_resolution is None
    statuses = [
        call.args[2]
        for call in telemetry.call_args_list
        if call.args[1] == "ai_curation.validation.status"
    ]
    assert statuses == ["retrying", "error"]
