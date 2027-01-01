"""Ingestion-time semantic resolution of figure and table locators."""

from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import asynccontextmanager
from threading import Lock
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from src.lib.config.env import require_env
from src.lib.config.models_loader import resolve_model_id
from src.lib.document_sources.figure_metadata import (
    PROVIDER_FIGURE_METADATA_SECTION,
    is_provider_figure_subsection,
    ordered_provider_figure_metadata_entries,
    provider_figure_semantic_ranges,
    strip_provider_figure_metadata_wrapper,
)
from src.lib.observability.cost_context import current_cost_context
from src.lib.observability.payload_contracts import (
    PayloadContractViolation,
    report_payload_contract_violation,
)
from src.lib.observability.sentry import (
    gen_ai_invoke_agent_span,
    set_redacted_ai_span_data,
)
from src.models.chunk import (
    DocumentChunk,
    FigureLocatorAnnotation,
    FigureLocatorResolution,
    ProviderFigureReference,
    ProviderSemanticRange,
)

if TYPE_CHECKING:
    from src.lib.openai_agents.config import ReasoningEffort

FIGURE_LOCATOR_PROMPT_VERSION = "figure-locator-v3"

# Candidate selection only. This pattern must never be used to derive semantics.
_LOCATOR_CANDIDATE_PATTERN = re.compile(
    r"\b(?:fig(?:ure)?s?|tables?|panels?)\b",
    re.IGNORECASE,
)
_SUPPLEMENTAL_QUALIFIER_PATTERN = re.compile(
    r"\b(?:supp(?:l(?:ement(?:ary|al)?)?)?\.?|figure\s+supplement)\b",
    re.IGNORECASE,
)
_STRUCTURED_REFERENCE_PATTERN = re.compile(
    r"^\s*(?:(?:(?P<modifier>supplementary|supplemental|suppl\.?|supp\.?)\s+)?"
    r"(?P<kind>fig(?:ure)?|table)\.?\s*)?"
    r"(?P<number>[A-Za-z]?\d+(?:\.\d+)*)"
    r"(?P<panels>[A-Za-z](?:\s*[,/&-]\s*[A-Za-z])*)?"
    r"(?:\s*\(\s*continued\s*\))?\s*$",
    re.IGNORECASE,
)
_ATOMIC_NUMBER_PATTERN = re.compile(r"^[A-Za-z]?\d+(?:\.\d+)*$")
_ATOMIC_PANEL_PATTERN = re.compile(r"^[A-Za-z0-9]+$")
_CLASSIFIER_PROMPT_PREFIX = (
    "Classify the locator expressions in every candidate below. Return one "
    "candidate result for every candidate_id.\n\n"
)

FigureLocatorCandidate = tuple[DocumentChunk, str]


class _ClassifierSlots:
    """Share permits between event loops without blocking their threads."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._active = 0
        self._waiters: deque[Future[None]] = deque()

    @asynccontextmanager
    async def slot(self, limit: int) -> AsyncIterator[None]:
        waiter = None
        with self._lock:
            if self._active < limit:
                self._active += 1
            else:
                waiter = Future[None]()
                self._waiters.append(waiter)
        if waiter is not None:
            try:
                # Only the lock holder can cancel or grant a queued permit.
                await asyncio.shield(asyncio.wrap_future(waiter))
            except asyncio.CancelledError:
                with self._lock:
                    if waiter.done():
                        self._release_locked()
                    else:
                        self._waiters.remove(waiter)
                        waiter.cancel()
                raise
        try:
            yield
        finally:
            with self._lock:
                self._release_locked()

    def _release_locked(self) -> None:
        if self._waiters:
            self._waiters.popleft().set_result(None)
        else:
            self._active -= 1


_classifier_slots = _ClassifierSlots()


class FigureLocatorMentionOutput(BaseModel):
    """One semantic locator expression returned verbatim by the classifier.

    The canonical reference is derived by the application from kind, number
    and panels; the classifier never returns it.
    """

    text: str = Field(..., min_length=1)
    cardinality: Literal["single", "multiple", "uncertain"]
    kind: Literal["figure", "table", "unknown"]
    number: str | None = None
    panels: list[str] = Field(default_factory=list)
    supplemental: bool = False


class FigureLocatorCandidateOutput(BaseModel):
    """Classifier result for one short batch candidate ID (``c0``..``cN``)."""

    candidate_id: str = Field(..., min_length=1)
    mentions: list[FigureLocatorMentionOutput] = Field(default_factory=list)


class FigureLocatorBatchOutput(BaseModel):
    """Structured output for all selected chunks in one ingestion batch."""

    candidates: list[FigureLocatorCandidateOutput]


async def resolve_figure_locators(
    chunks: list[DocumentChunk],
    *,
    provider_figure_metadata: Sequence[Mapping[str, object]] | None = None,
    record_batch_count: Callable[[int], None] | None = None,
) -> list[DocumentChunk]:
    """Annotate final chunks before storage and return the same ordered list.

    A broad lexical check only chooses which generic chunks are sent to the
    classifier. Provider-caption chunks are selected independently so captions
    without explicit locator words can still use their structured sidecar
    reference. Any missing, malformed, or non-unique model result fails closed.
    """

    model_name = resolve_model_id(require_env("FIGURE_LOCATOR_LLM_MODEL"))
    configured_reasoning = require_env("FIGURE_LOCATOR_LLM_REASONING")
    from src.lib.openai_agents.config import require_model_reasoning_effort

    reasoning_effort = require_model_reasoning_effort(
        model_name,
        configured_reasoning,
    )
    _attach_provider_references(chunks, provider_figure_metadata)

    candidates: list[FigureLocatorCandidate] = []
    for chunk in chunks:
        provider_chunk = _is_provider_figure_chunk(chunk)
        candidate_text = (
            strip_provider_figure_metadata_wrapper(
                chunk.content,
                _provider_subsection(chunk),
            )
            if provider_chunk
            else chunk.content
        )
        should_classify = (
            bool(candidate_text)
            if provider_chunk
            else is_figure_locator_candidate(candidate_text)
        )
        if should_classify:
            candidates.append((chunk, candidate_text))

    if len({chunk.id for chunk, _ in candidates}) != len(candidates):
        raise ValueError("figure locator input contains duplicate candidate IDs")

    from src.lib.openai_agents.config import (
        get_figure_locator_resolution_batch_max_chars,
        get_figure_locator_resolution_max_concurrency,
    )

    batches = _batch_candidates(
        candidates,
        max_prompt_chars=get_figure_locator_resolution_batch_max_chars(),
    )
    if record_batch_count is not None:
        record_batch_count(len(batches))
    limit = get_figure_locator_resolution_max_concurrency()
    pending = iter(batches)
    workers: list[asyncio.Task[None]] = []
    failure: Exception | asyncio.CancelledError | None = None

    async def classify_batches() -> None:
        nonlocal failure
        try:
            for batch in pending:
                async with _classifier_slots.slot(limit):
                    await _resolve_batch(batch, model_name=model_name, reasoning_effort=reasoning_effort)
        except (Exception, asyncio.CancelledError) as exc:
            if failure is None:
                failure = exc
                # Stop siblings before yielding. Only the import owner propagates
                # the terminal error, after the group has drained SDK cleanup.
                for worker in workers:
                    if worker is not asyncio.current_task() and not worker.cancelling():
                        worker.cancel()

    async with asyncio.TaskGroup() as group:
        for _ in range(min(limit, len(batches))):
            workers.append(group.create_task(classify_batches()))
    if failure is not None:
        raise failure
    return chunks


async def _resolve_batch(
    batch: Sequence[FigureLocatorCandidate], *, model_name: str, reasoning_effort: ReasoningEffort,
) -> None:
    output = await _call_figure_locator_classifier(
        batch,
        model_name=model_name,
        reasoning_effort=reasoning_effort,
    )
    outputs_by_id = _validated_outputs_by_id(output, batch)

    for position, (chunk, _candidate_text) in enumerate(batch):
        result = outputs_by_id[_short_candidate_id(position)]
        annotations = _map_mentions_to_chunk(
            chunk.content,
            result.mentions,
            allowed_ranges=_provider_semantic_ranges(chunk),
        )
        if annotations is None:
            _set_resolution(
                chunk,
                status="uncertain",
                annotations=[],
                model_name=model_name,
                reasoning_effort=reasoning_effort,
            )
        else:
            _set_resolution(
                chunk,
                status="resolved",
                annotations=annotations,
                model_name=model_name,
                reasoning_effort=reasoning_effort,
            )


def is_figure_locator_candidate(text: str) -> bool:
    """Return whether broad anchor words justify one classifier candidate."""

    return bool(_LOCATOR_CANDIDATE_PATTERN.search(text))


async def _call_figure_locator_classifier(
    candidates: Sequence[FigureLocatorCandidate],
    *,
    model_name: str,
    reasoning_effort: ReasoningEffort,
) -> FigureLocatorBatchOutput:
    from agents import Agent  # pyright: ignore[reportMissingImports]
    from src.lib.openai_agents.config import (
        PromptCacheIdentity,
        build_model_settings,
        get_figure_locator_resolution_contract_retries,
        get_figure_locator_resolution_max_turns,
        get_model_for_agent,
    )
    from src.lib.openai_agents.runner import run_agent_with_owned_openai_resources

    settings = build_model_settings(
        model_name,
        temperature=0.0,
        reasoning_effort=reasoning_effort,
        prompt_cache=PromptCacheIdentity(
            agent_key="figure_locator_classifier",
            static_prompt=_CLASSIFIER_INSTRUCTIONS,
        ),
    )
    agent = Agent(
        name="Figure Locator Classifier",
        instructions=_CLASSIFIER_INSTRUCTIONS,
        model=get_model_for_agent(model_name),
        model_settings=settings,
        output_type=FigureLocatorBatchOutput,
    )
    prompt = _classifier_prompt(candidates)
    from src.lib.observability.cost_context import agent_identity, attach_agent_cost_identity
    attach_agent_cost_identity(agent, agent_identity(
        "figure_locator_classifier", agent.name, "classifier",
    ))

    with gen_ai_invoke_agent_span(
        agent_name=agent.name,
        model=model_name,
        conversation_id=None,
        workflow="figure_locator_resolution",
        agent_key="figure_locator_classifier",
        agent_source="runtime",
        input_preview={
            "candidate_count": len(candidates),
            "candidate_ids": [chunk.id for chunk, _ in candidates],
        },
        finalization_required=False,
    ) as sentry_span:
        try:
            contract_retries = get_figure_locator_resolution_contract_retries()
            attempt = 0
            while True:
                result = await run_agent_with_owned_openai_resources(
                    agent,
                    prompt,
                    max_turns=get_figure_locator_resolution_max_turns(),
                )
                output = result.final_output
                if not isinstance(output, FigureLocatorBatchOutput):
                    raise ValueError("figure locator classifier returned no structured output")
                try:
                    _validated_outputs_by_id(output, candidates)
                except ValueError as contract_error:
                    if attempt == contract_retries:
                        set_redacted_ai_span_data(
                            sentry_span, "ai_curation.validation.retry_count", attempt
                        )
                        if _report_candidate_id_contract_failure(
                            str(contract_error),
                            retries=attempt,
                            contract_retries=contract_retries,
                            model_name=model_name,
                            candidates=candidates,
                        ):
                            setattr(contract_error, "_ai_curation_sentry_captured", True)
                        raise
                    set_redacted_ai_span_data(
                        sentry_span, "ai_curation.validation.status", "retrying"
                    )
                    agent.instructions = _CLASSIFIER_INSTRUCTIONS + (
                        "\nCorrection required: the previous response failed exact "
                        "candidate_id coverage. Return every candidate_id in the "
                        "input (c0, c1, ...) exactly once, unchanged, with no "
                        "additional IDs. "
                        "Include candidates with no mentions using an empty mentions "
                        "list. Check the complete ID set before returning."
                    )
                    attempt += 1
                    continue
                break
        except Exception as exc:
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.validation.status",
                "error",
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.error.detail",
                {
                    "message": str(exc),
                    "error_type": type(exc).__name__,
                    "phase": "figure_locator_resolution",
                },
            )
            raise

        set_redacted_ai_span_data(
            sentry_span, "ai_curation.validation.retry_count", attempt
        )
        set_redacted_ai_span_data(
            sentry_span,
            "ai_curation.validation.status",
            "accepted",
        )
        set_redacted_ai_span_data(
            sentry_span,
            "ai_curation.agent.output",
            {
                "candidate_count": len(output.candidates),
                "mention_count": sum(
                    len(candidate.mentions) for candidate in output.candidates
                ),
            },
        )
        return output


def _report_candidate_id_contract_failure(
    detail: str,
    *,
    retries: int,
    contract_retries: int,
    model_name: str,
    candidates: Sequence[FigureLocatorCandidate],
) -> bool:
    """Report once that a batch failed candidate ID coverage after all retries.

    The detail names short candidate IDs only, never chunk text. Returns whether
    Sentry accepted the report.
    """

    cost_context = current_cost_context()
    return report_payload_contract_violation(
        PayloadContractViolation(
            category="contract_serialization_failure",
            component="figure_locator",
            message=(
                "Figure locator classifier failed candidate ID coverage after "
                f"{retries} correction retr{'y' if retries == 1 else 'ies'}: {detail}"
            ),
            measured=retries,
            unit="correction_retries",
            limit=contract_retries,
            setting="FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES",
            field="candidates",
        ),
        phase="figure_locator_resolution",
        model=model_name,
        agent="figure_locator_classifier",
        correlation={
            "outcome": "failed",
            "contract_retries": retries,
            "candidate_count": len(candidates),
            "document_id": candidates[0][0].document_id,
            "job_id": cost_context.get("job_id"),
            "run_id": cost_context.get("run_id"),
        },
    )


def _map_mentions_to_chunk(
    chunk_text: str,
    mentions: Sequence[FigureLocatorMentionOutput],
    *,
    allowed_ranges: Sequence[tuple[int, int]] | None = None,
) -> list[FigureLocatorAnnotation] | None:
    annotations: list[FigureLocatorAnnotation] = []
    for mention in mentions:
        offsets = _unique_text_offsets(
            chunk_text,
            mention.text,
            allowed_ranges=allowed_ranges,
        )
        if len(offsets) != 1:
            return None
        start = offsets[0]
        cardinality = mention.cardinality
        is_supplemental = _is_supplemental_mention(mention)
        canonical_reference = (
            _canonical_from_semantic_mention(mention)
            if cardinality == "single"
            else None
        )
        # Link serialization cannot revise the classifier's interpretation.
        # A missing canonical reference explicitly means no link is available.
        annotations.append(
            FigureLocatorAnnotation(
                text=mention.text,
                char_start=start,
                char_end=start + len(mention.text),
                cardinality=cardinality,
                kind=mention.kind,
                number=mention.number,
                panels=mention.panels,
                supplemental=is_supplemental,
                canonical_reference=(
                    canonical_reference if cardinality == "single" else None
                ),
            )
        )
    return annotations


def _is_supplemental_mention(mention: FigureLocatorMentionOutput) -> bool:
    return bool(mention.supplemental or _SUPPLEMENTAL_QUALIFIER_PATTERN.search(mention.text))


def _canonical_from_semantic_mention(
    mention: FigureLocatorMentionOutput,
) -> str | None:
    """Normalize trusted structured singleton fields, not locator prose."""

    if not mention.number or not _ATOMIC_NUMBER_PATTERN.fullmatch(mention.number):
        return None
    if mention.kind == "figure":
        kind: Literal["figure", "table"] = "figure"
    elif mention.kind == "table":
        kind = "table"
    else:
        return None
    normalized_panels = [panel.strip().upper() for panel in mention.panels if panel.strip()]
    if len(normalized_panels) > 1 or any(
        not _ATOMIC_PANEL_PATTERN.fullmatch(panel) for panel in normalized_panels
    ):
        return None
    return _canonical_reference(
        kind,
        mention.number.strip().upper(),
        normalized_panels,
        supplemental=_is_supplemental_mention(mention),
    )


def _unique_text_offsets(
    source: str,
    target: str,
    *,
    allowed_ranges: Sequence[tuple[int, int]] | None = None,
) -> list[int]:
    offsets: list[int] = []
    ranges = (
        ((0, len(source)),)
        if allowed_ranges is None
        else allowed_ranges
    )
    for range_start, range_end in ranges:
        start = max(0, range_start)
        end = min(len(source), range_end)
        while start < end:
            index = source.find(target, start, end)
            if index < 0:
                break
            if index not in offsets:
                offsets.append(index)
                if len(offsets) > 1:
                    return offsets
            start = index + 1
    return offsets


def _provider_semantic_ranges(
    chunk: DocumentChunk,
) -> list[tuple[int, int]] | None:
    if not _is_provider_figure_chunk(chunk):
        return None
    reference = chunk.metadata.provider_figure_reference
    if reference is None:
        return []
    return [
        (semantic_range.char_start, semantic_range.char_end)
        for semantic_range in reference.semantic_ranges
    ]


def _short_candidate_id(position: int) -> str:
    """Model-facing ID for the candidate at ``position`` in one batch."""

    return f"c{position}"


def _classifier_prompt(candidates: Sequence[FigureLocatorCandidate]) -> str:
    payload = [
        {"candidate_id": _short_candidate_id(position), "text": candidate_text}
        for position, (_chunk, candidate_text) in enumerate(candidates)
    ]
    return _CLASSIFIER_PROMPT_PREFIX + json.dumps(payload, ensure_ascii=False)


def _batch_candidates(
    candidates: Sequence[FigureLocatorCandidate],
    *,
    max_prompt_chars: int,
) -> list[list[FigureLocatorCandidate]]:
    """Partition candidates without truncating any source text."""

    batches: list[list[FigureLocatorCandidate]] = []
    current: list[FigureLocatorCandidate] = []
    for candidate in candidates:
        if len(_classifier_prompt((candidate,))) > max_prompt_chars:
            raise ValueError(
                "figure locator candidate exceeds "
                "FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS"
            )
        proposed = [*current, candidate]
        if current and len(_classifier_prompt(proposed)) > max_prompt_chars:
            batches.append(current)
            current = [candidate]
        else:
            current = proposed
    if current:
        batches.append(current)
    return batches


def _validated_outputs_by_id(
    output: FigureLocatorBatchOutput,
    candidates: Sequence[FigureLocatorCandidate],
) -> dict[str, FigureLocatorCandidateOutput]:
    """Return results keyed by short candidate ID after exact coverage checks."""

    outputs_by_id: dict[str, list[FigureLocatorCandidateOutput]] = {}
    for result in output.candidates:
        outputs_by_id.setdefault(result.candidate_id, []).append(result)

    expected_ids = {_short_candidate_id(position) for position in range(len(candidates))}
    if (
        len(output.candidates) != len(candidates)
        or set(outputs_by_id) != expected_ids
        or any(len(results) != 1 for results in outputs_by_id.values())
    ):
        raise ValueError(
            "figure locator classifier violated the exact candidate_id batch contract"
        )
    return {
        candidate_id: results[0]
        for candidate_id, results in outputs_by_id.items()
    }


def _set_resolution(
    chunk: DocumentChunk,
    *,
    status: Literal["resolved", "uncertain"],
    annotations: list[FigureLocatorAnnotation],
    model_name: str,
    reasoning_effort: str,
) -> None:
    chunk.metadata.figure_locator_resolution = FigureLocatorResolution(
        prompt_version=FIGURE_LOCATOR_PROMPT_VERSION,
        model=model_name,
        reasoning=reasoning_effort,
        status=status,
        annotations=annotations,
    )


def _is_provider_figure_chunk(chunk: DocumentChunk) -> bool:
    section_path = chunk.section_path or chunk.metadata.section_path or []
    return (
        chunk.parent_section == PROVIDER_FIGURE_METADATA_SECTION
        or chunk.subsection == PROVIDER_FIGURE_METADATA_SECTION
        or is_provider_figure_subsection(chunk.subsection)
        or any(
            title == PROVIDER_FIGURE_METADATA_SECTION
            or is_provider_figure_subsection(title)
            for title in section_path
        )
    )


def _provider_subsection(chunk: DocumentChunk) -> str | None:
    if is_provider_figure_subsection(chunk.subsection):
        return chunk.subsection
    section_path = chunk.section_path or chunk.metadata.section_path or []
    return next(
        (
            str(title)
            for title in reversed(section_path)
            if is_provider_figure_subsection(title)
        ),
        None,
    )


def _attach_provider_references(
    chunks: Sequence[DocumentChunk],
    entries: Sequence[Mapping[str, object]] | None,
) -> None:
    ordered_entries = ordered_provider_figure_metadata_entries(entries)
    entry_index = 0
    active_reference: ProviderFigureReference | None = None
    active_subsection: str | None = None

    for chunk in chunks:
        if not _is_provider_figure_chunk(chunk):
            continue
        subsection = _provider_subsection(chunk)
        starts_provider_item = (
            is_provider_figure_subsection(subsection)
            and (
                active_reference is None
                or subsection != active_subsection
                or chunk.element_type == "Title"
            )
        )
        if starts_provider_item:
            active_subsection = subsection
            active_reference = (
                _provider_reference(ordered_entries[entry_index])
                if entry_index < len(ordered_entries)
                else None
            )
            entry_index += 1
        if active_reference is None:
            chunk.metadata.provider_figure_reference = None
            continue
        semantic_ranges = [
            ProviderSemanticRange(char_start=start, char_end=end)
            for start, end in provider_figure_semantic_ranges(
                chunk.content,
                subsection,
            )
        ]
        chunk.metadata.provider_figure_reference = active_reference.model_copy(
            deep=True,
            update={"semantic_ranges": semantic_ranges},
        )


def _provider_reference(entry: Mapping[str, object]) -> ProviderFigureReference:
    raw_label = _clean_optional(entry.get("figure_label"))
    raw_number = _clean_optional(entry.get("figure_number"))
    parsed_label = _parse_structured_reference(raw_label, default_kind="figure")
    parsed_number = _parse_structured_reference(raw_number, default_kind="figure")
    if (raw_label and parsed_label is None) or (
        raw_number and parsed_number is None
    ):
        return ProviderFigureReference(
            raw_label=raw_label,
            raw_number=raw_number,
            status="invalid",
        )
    parsed_values = [value for value in (parsed_label, parsed_number) if value]

    if not parsed_values:
        return ProviderFigureReference(
            raw_label=raw_label,
            raw_number=raw_number,
            status="invalid",
        )

    if len(parsed_values) == 2 and not _provider_values_compatible(
        parsed_values[0], parsed_values[1]
    ):
        return ProviderFigureReference(
            raw_label=raw_label,
            raw_number=raw_number,
            status="conflict",
        )

    kind, number, panels, _ = max(parsed_values, key=lambda value: len(value[2]))
    supplemental = any(value[3] for value in parsed_values)
    if len(panels) > 1:
        return ProviderFigureReference(
            raw_label=raw_label,
            raw_number=raw_number,
            status="multiple",
            kind=kind,
            number=number,
            panels=panels,
            supplemental=supplemental,
        )
    canonical = _canonical_reference(kind, number, panels, supplemental=supplemental)
    return ProviderFigureReference(
        raw_label=raw_label,
        raw_number=raw_number,
        status="single",
        kind=kind,
        number=number,
        panels=panels,
        supplemental=supplemental,
        canonical_reference=canonical,
    )


def _parse_structured_reference(
    value: str | None,
    *,
    default_kind: Literal["figure", "table"],
) -> tuple[Literal["figure", "table"], str, list[str], bool] | None:
    if not value:
        return None
    match = _STRUCTURED_REFERENCE_PATTERN.fullmatch(value)
    if not match:
        return None
    raw_kind = (match.group("kind") or "").lower()
    kind: Literal["figure", "table"] = (
        "table" if raw_kind == "table" else default_kind
    )
    number = match.group("number").upper()
    supplemental = bool(match.group("modifier"))
    panels_text = match.group("panels") or ""
    panels = [
        token.upper()
        for token in re.findall(r"[A-Za-z]", panels_text)
    ]
    return kind, number, panels, supplemental


def _provider_values_compatible(
    left: tuple[Literal["figure", "table"], str, list[str], bool],
    right: tuple[Literal["figure", "table"], str, list[str], bool],
) -> bool:
    if left[0] != right[0] or left[1].casefold() != right[1].casefold():
        return False
    return not left[2] or not right[2] or left[2] == right[2]


def _canonical_reference(
    kind: Literal["figure", "table"],
    number: str,
    panels: Sequence[str],
    *,
    supplemental: bool = False,
) -> str:
    base = "Figure" if kind == "figure" else "Table"
    prefix = f"Supplementary {base}" if supplemental else base
    panel_suffix = panels[0] if panels else ""
    return f"{prefix} {number}{panel_suffix}"


def _clean_optional(value: object) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


_CLASSIFIER_INSTRUCTIONS = """You resolve figure and table locator expressions in source text.

The input is a JSON array of candidates with short IDs (c0, c1, ...). Analyze
each candidate once and return exactly one result with the same candidate_id.
Candidate selection has already happened; do not assume every candidate
contains a semantic locator.

For every locator expression:
- Copy `text` verbatim from the candidate. Include the complete expression,
  especially joined panels or alternatives such as "Fig. 1A,B" or
  "Figure 1A and Figure 1B".
- Set cardinality to `single` only when the expression identifies exactly one
  figure/table location. Set `multiple` for ranges, lists, alternatives, or
  more than one panel. Set `uncertain` when the expression cannot be resolved
  safely. Deictic expressions such as "the upper panel" or "the left panel"
  are uncertain locators, not absent locators.
- Set kind to figure, table, or unknown; include number and panels only when
  explicit in the source. Set supplemental to true whenever the expression
  carries a supplementary/supplemental qualifier (for example "Supp Fig. 1C",
  "Supplementary Figure 1C", "Supplemental Fig. S1C", or "Supp. Table 2"), and
  false for main figures/tables. The application builds the normalized
  reference from these fields.
- Group a semantically linked multi-part expression into one mention. Keep
  unrelated locator expressions as separate mentions so their exact source
  spans remain distinguishable.
- Return an empty mentions list when the candidate contains no semantic
  figure/table locator. Metadata labels, filenames, and generated headings are
  not source-text locators.

Never invent text, expand shorthand into text not present in the source, or
infer a singleton from an ambiguous or plural expression.
"""
