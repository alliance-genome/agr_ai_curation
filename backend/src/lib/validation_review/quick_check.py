"""Decisions quick check for supervisor review (strict_skip gate and shadow observer).

Each open review packet is sent to the Decisions model with fixed questions about
every top-level record: is it within the request, is an identity value missing
from or contradicted by its quotes, is it outside this study's own work, what
should happen to it, and does each validator answer name the same entity and
species. Each packet (or each contiguous record-group batch when a large packet
exceeds ``VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS`` or
``MAX_QUESTIONS_PER_REQUEST``) is asked twice at the same time, with records in
forward and in reversed order, because order shifts the answers. Multi-batch
packets run batches sequentially (two concurrent orders per batch) and merge the
results before code averages the two orders and applies each calibrated rule to
compute candidate routes (skip review, remove, or supervisor review).

In ``strict_skip`` mode (default), the check runs synchronously before the
supervisor reviewer starts and auto-accepts only structurally eligible top-level
records routed to ``strict == "skip"`` (never auto-removing records). If every
obligation is ready after advancing dependent validators, the supervisor reviewer
is skipped (0 turns). Any pre-commit operational failure fails open to the full
supervisor review; once auto-accepts have committed, post-commit errors (such as
wave-2 advancement stops or status-read failures) propagate through the normal
review-stop handler with those committed accepts retained.

In ``shadow`` mode, the check runs asynchronously alongside supervisor review as
a pure observer that changes no review state, packet content, reviewer prompt or
curator-visible result.

The model owns every judgment of meaning. Code only builds the input from the
pinned packet, averages and compares returned probabilities with fixed
thresholds, and checks declared record structure and eligibility before applying
any skip decision.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

from .decisions_transport import (
    DecisionsCallResult,
    QuickCheckResponseError,
    QuickCheckUnavailable as QuickCheckUnavailable,
    actor_id_for_model,
    build_decisions_transport,
    resolve_quick_check_provider_model,
)

logger = logging.getLogger(__name__)

EVENT_TYPE = "review_quick_check.shadow"
STRICT_SKIP_EVENT_TYPE = "review_quick_check.strict_skip"
# Provider request contract: one Decisions request carries 1 to 400 questions.
MAX_QUESTIONS_PER_REQUEST = 400
FORWARD, REVERSED = "forward", "reversed"


@dataclass(frozen=True)
class Question:
    """One question asked about every record, or about every resolved validator answer."""

    key: str
    kind: str
    text: str
    # A yes answer counts against the record; rules compare 1 - p.
    negated: bool = False
    per_validator_answer: bool = False
    choices: tuple[dict, ...] = ()


@dataclass(frozen=True)
class Rule:
    """A would-be route. Scores are order-averaged and oriented (1 - p for negated questions)."""

    name: str
    # A top-level object record is removed when its scope score is below this.
    remove_scope_below: float
    # Skip the supervisor when every listed score is at least its minimum; None never skips.
    skip_at_least: tuple[tuple[str, float], ...] | None


@dataclass(frozen=True)
class Definition:
    """Everything one calibration measured: wording, input format, orders and rules."""

    wording_id: str
    questions: tuple[Question, ...]
    orders: tuple[str, ...]
    scope_key: str
    validator_key: str
    rules: tuple[Rule, ...]
    request_max_chars: int
    quote_max_chars: int
    value_max_chars: int
    validator_detail_max_chars: int


# Texts are copied verbatim from the 2026-11-07 Decisions trial question bank
# (configs.py) and the rules from its final report. Changing any text, cap,
# order or threshold makes a new wording_id that needs its own calibration.
DEFINITION = Definition(
    wording_id="v6-shadow",
    questions=(
        Question("scope_lenient", "predicate", (
            "Record {r} could reasonably be part of what the curator's request asks for. Answer no only when it is "
            "clearly outside the request: a different kind of thing than requested, or a control, comparison or "
            "background item the request does not cover. If the request could fairly be read to include it, "
            "answer yes.")),
        Question("sup_neg", "predicate", (
            "Some identity value of record {r} (the entity it names, its type, or an identifier or source code it "
            "gives) is missing from its quoted evidence or contradicts it. Ignore rationale, notes and other "
            "interpretive text."), negated=True),
        Question("own_neg", "predicate", (
            "The evidence suggests record {r} was not part of this study's own experiments: it is only cited from "
            "earlier work, taken from another group's data, images or collections, or mentioned as background."),
            negated=True),
        Question("val_entity", "predicate", (
            "Validator answer {v} names the same entity that record {r} and its quoted evidence describe (the same "
            "gene, term, chemical or reagent, in the same species), rather than a different one."),
            per_validator_answer=True),
        Question("choice3", "choice", "What should happen to record {r} before it is saved for the curator?",
                 choices=(
                     {"value": "accept", "description": (
                         "Save it as-is: it is part of what the curator asked for, it comes from this study, and its "
                         "quoted evidence supports the entity, type and identifiers it gives.")},
                     {"value": "remove_out_of_scope", "description": (
                         "Drop it: it is clearly not what the curator asked for, such as a control, comparator, "
                         "background item or a different kind of thing.")},
                     {"value": "needs_review", "description": (
                         "A reviewer should look at the paper first: the evidence is thin, the identity or role is "
                         "unclear, or it may come from other work rather than this study.")},
                 )),
    ),
    orders=(FORWARD, REVERSED),
    scope_key="scope_lenient",
    validator_key="val_entity",
    rules=(
        Rule("removal_only", 0.5, None),
        Rule("balanced", 0.3, (("scope_lenient", 0.8), ("sup_neg", 0.8), ("own_neg", 0.9), ("val_entity", 0.8))),
        Rule("strict", 0.3, (("scope_lenient", 0.8), ("sup_neg", 0.8), ("own_neg", 0.9), ("val_entity", 0.8),
                             ("choice3:accept", 0.5))),
    ),
    request_max_chars=3000,
    quote_max_chars=1500,
    value_max_chars=600,
    validator_detail_max_chars=400,
)

# The platform's reference roles (as in evidence_summary.py): records that
# support another record rather than answer the request. They always stay with
# the supervisor. Every other role, or none, is a top-level record.
SUB_RECORD_ROLES = frozenset({"metadata_only", "supporting_reference", "validated_reference"})
# Claim records are top-level but never removed by a rule.
CLAIM_TYPES = ("generic_claim",)
# Validator states that carry no resolved answer for the model to compare.
UNANSWERED_VALIDATOR_STATES = (None, "failed", "not_validated", "no_completion")


@dataclass
class _ReviewScope:
    curator_request: str | None
    record: Any
    checked: set[str] = field(default_factory=set)


_SCOPE: ContextVar[_ReviewScope | None] = ContextVar("validation_review_quick_check", default=None)
# Strong references keep fire-and-forget checks alive until they finish.
_RUNNING: set[asyncio.Task] = set()


@contextmanager
def review_scope(curator_request, record):
    """Bind one supervisor review's request and extraction record for packets it pins.

    Nothing is read here; the record is inspected only inside the guarded check.
    """
    token = _SCOPE.set(_ReviewScope(curator_request, record))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def packet_pinned(context, page):
    """Start the shadow check for the packet a reviewer read just pinned; never raises or waits."""
    try:
        scope = _SCOPE.get()
        if scope is None:
            return
        from src.lib.openai_agents.config import get_validation_review_quick_check_mode

        if get_validation_review_quick_check_mode() != "shadow":
            return
        packet_id = page["packet_id"]
        if packet_id in scope.checked:
            return
        scope.checked.add(packet_id)
        from src.lib.batch.cancellation import run_document_child
        from src.lib.openai_agents.paper_run_budget import (
            PaperRunBudgetExceededError,
            run_paper_budget_child,
        )

        task = asyncio.get_running_loop().create_task(
            run_document_child(run_paper_budget_child, _observe, context, packet_id, scope)
        )
        _RUNNING.add(task)

        def _cleanup_task(done_task: asyncio.Task) -> None:
            _RUNNING.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if isinstance(exc, PaperRunBudgetExceededError):
                _log_cancelled(packet_id)

        task.add_done_callback(_cleanup_task)
    except Exception as error:
        _report_failure(type(error).__name__)


def review_request(curator_request, execution_context, definition=DEFINITION):
    """The request text the input quotes, chosen as in the calibration trial.

    A chat review quotes the curator's own question. A flow step, or a chat
    turn without a question, quotes the request the extractor actually ran.
    """
    context = execution_context or {}
    delegation = context.get("executed_query")
    if context.get("source_kind", "chat") == "chat" and curator_request:
        text, source = curator_request, "curator_request"
    elif delegation:
        text, source = delegation, "delegation"
    elif curator_request:
        text, source = curator_request, "curator_request"
    else:
        return None, "none"
    if len(text) > definition.request_max_chars:
        text = text[:definition.request_max_chars] + " [truncated]"
    return text, source


def _short(value, cap):
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= cap else text[:cap] + '…"'


def _quote(evidence, handle):
    from .record_source import packet_quote

    seen = set()
    while handle is not None and handle not in seen:
        seen.add(handle)
        item = evidence.get(handle) or {}
        quote = packet_quote(item)
        if quote is not None:
            return quote
        handle = item.get("same_quote_as")
    return None


def record_kind(record):
    """object, claim or sub_record, from the record's declared role and type."""
    if record["role"] in SUB_RECORD_ROLES:
        return "sub_record"
    if record["type"] in CLAIM_TYPES or record["role"] in CLAIM_TYPES:
        return "claim"
    return "object"


def _record_values(values):
    """A record's values in the two shapes the review packet gives them.

    The packet carries a record's payload, except that a payload which is itself
    one saved evidence record is replaced by that evidence's handle (see
    reads._PacketEvidence.inline). The calibration trial rendered such a handle
    as a single "value" entry.
    """
    if isinstance(values, dict):
        return {key: value for key, value in values.items() if key != "class_key"}
    if isinstance(values, str):
        return {"value": values}
    raise TypeError("Review packet record values must be a payload object or an evidence handle")


def packet_records(body, definition=DEFINITION):
    """Each numbered packet record, with its values, quotes and validator items when its source is available.

    As in the calibration trial, every record with its saved source is rendered
    in the input and numbered with the others. Only top-level records are asked
    about; sub-records get no questions.
    """
    evidence = body["evidence"]
    records = []
    for item in body["records"]:
        if item["record"] is None:
            continue
        record = {
            "record": item["record"],
            "target_id": item.get("target_id"),
            "type": item.get("type"),
            "role": item.get("role"),
            "source_available": "source_unavailable" not in item,
        }
        record["kind"] = record_kind(record)
        record["asked"] = record["source_available"] and record["kind"] != "sub_record"
        if record["source_available"]:
            record.update(
                values=_record_values(item["values"]),
                evidence=[
                    {"id": handle, "page": (evidence.get(handle) or {}).get("page"),
                     "section": (evidence.get(handle) or {}).get("section"),
                     "quote": (_quote(evidence, handle) or "")[:definition.quote_max_chars]}
                    for handle in item.get("evidence") or []
                ],
                validators=[
                    {"validator": entry.get("validator"), "field": entry.get("field"),
                     "status": entry.get("status") or entry.get("outcome"),
                     "values": entry.get("values"), "explanation": entry.get("explanation")}
                    for entry in item.get("review") or []
                    if entry.get("review") != "record" and "handle" in entry
                ],
            )
        records.append(record)
    return records


def rendered_records(records):
    """Records in the input: every record whose saved source is available, sub-records included."""
    return [record for record in records if record["source_available"]]


def ordered(records, order):
    """Records in one call's order, each with the label it carries in that call."""
    sequence = records if order == FORWARD else list(reversed(records))
    return [(f"R{index + 1}", record) for index, record in enumerate(sequence)]


def _record_block(rid, record, definition):
    role = f", role {record['role']}" if record["role"] else ""
    lines = [f"Record {rid} ({record['type']}{role}):"]
    for key, value in record["values"].items():
        lines.append(f"  {key}: {_short(value, definition.value_max_chars)}")
    if not record["evidence"]:
        lines.append("  (no evidence quotes)")
    for item in record["evidence"]:
        # A quote from a file with no pages (converted text) has no page: only what is known is named.
        place = ", ".join(part for part in (
            f"page {item['page']}" if item["page"] is not None else None, item["section"] or None,
        ) if part)
        label = f"{item['id']} ({place})" if place else item["id"]
        lines.append(f"  evidence {label}: \"{item['quote']}\"")
    for index, validator in enumerate(record["validators"]):
        parts = [f"validator answer {rid}V{index + 1} ({validator['validator']}, field {validator['field']}): "
                 f"status {validator['status']}"]
        if validator["values"]:
            parts.append(f"resolved values {_short(validator['values'], definition.validator_detail_max_chars)}")
        if validator["explanation"]:
            parts.append(f"explanation {_short(validator['explanation'], definition.validator_detail_max_chars)}")
        lines.append("  " + "; ".join(parts))
    return "\n".join(lines)


def build_input(request, labelled, definition=DEFINITION):
    head = [
        "A curator asked an AI curation assistant this request about one publication:",
        f'"{request or "(no request text recorded)"}"',
        "",
        "The assistant extracted the records below. Each record lists its saved values, the exact sentences quoted "
        "from the paper as evidence, and, where a database validator was run, the validator's answer.",
        "",
    ]
    return "\n".join(head) + "\n" + "\n\n".join(
        _record_block(rid, record, definition) for rid, record in labelled)


def validator_indexes(record):
    """1-based positions of the validator items that carry a resolved answer to compare."""
    return [index + 1 for index, validator in enumerate(record["validators"])
            if validator["status"] not in UNANSWERED_VALIDATOR_STATES]


def record_questions(rid, record, definition=DEFINITION):
    """The questions for one record, each with what it asks about: (question, key, validator index)."""
    asked = []
    for question in definition.questions:
        if question.per_validator_answer:
            for index in validator_indexes(record):
                vid = f"{rid}V{index}"
                asked.append(({"type": "predicate", "name": f"{question.key}__{vid}",
                               "instructions": question.text.format(r=rid, v=vid)}, question.key, index))
            continue
        item = {"type": question.kind, "name": f"{question.key}__{rid}", "instructions": question.text.format(r=rid)}
        if question.kind == "choice":
            item["choices"] = [dict(choice) for choice in question.choices]
        asked.append((item, question.key, None))
    return asked


def chunks(questions):
    return [questions[start:start + MAX_QUESTIONS_PER_REQUEST]
            for start in range(0, len(questions), MAX_QUESTIONS_PER_REQUEST)]


def _mean(values):
    return sum(values) / len(values)


def oriented_scores(answers, record, definition=DEFINITION):
    """Order-averaged scores the rules compare, from each order's answers about one record.

    A score is present only when every order answered it. Negated questions are
    turned around (1 - p) so that, as in the trial's rules, higher is better.
    """
    scores = {}
    for question in definition.questions:
        if question.per_validator_answer:
            indexes = validator_indexes(record)
            per_answer = [[order_answers.get(question.key, {}).get(index) for order_answers in answers.values()]
                          for index in indexes]
            if indexes and all(None not in values for values in per_answer):
                scores[question.key] = min(_mean(values) for values in per_answer)
            continue
        values = [order_answers.get(question.key) for order_answers in answers.values()]
        if None in values:
            continue
        if question.kind == "choice":
            for choice in question.choices:
                scores[f"{question.key}:{choice['value']}"] = _mean([value[choice["value"]] for value in values])
        else:
            mean = _mean(values)
            scores[question.key] = 1 - mean if question.negated else mean
    return scores


def route(record, scores, rule, definition=DEFINITION):
    """The route one rule gives one record, and why when the reason is structural or missing answers."""
    if not record["source_available"]:
        return "sol", "source_unavailable"
    if record["kind"] == "sub_record":
        return "sol", "sub_record"
    scope = scores.get(definition.scope_key)
    if record["kind"] == "object" and scope is not None and scope < rule.remove_scope_below:
        return "remove", None
    if rule.skip_at_least is None:
        return "sol", "unanswered" if record["kind"] == "object" and scope is None else None
    needed = [(key, floor) for key, floor in rule.skip_at_least
              if not (key == definition.validator_key and not validator_indexes(record))]
    if any(key not in scores for key, _ in needed):
        return "sol", "unanswered"
    if all(scores[key] >= floor for key, floor in needed):
        return "skip", None
    return "sol", None


def _decisions_client(provider: str | None = None):
    return build_decisions_transport(provider)


def _sum_usage(parts):
    if any(part is None for part in parts):
        return None
    return {key: sum(part[key] for part in parts) for key in parts[0]} if parts else None


_BATCH_SKIPPED = object()


@dataclass(frozen=True)
class OrderCall:
    """One order's request: its shared input and every question, with what each asks about."""

    order: str
    input: str
    # (question, packet record label, question key, validator index or None)
    asked: tuple
    batch_index: int | None = None


@dataclass(frozen=True)
class PreparedCheck:
    """Everything built from the pinned packet before any request is sent."""

    records: tuple
    calls: tuple[OrderCall, ...]


class QuickCheckBatchTooLargeError(RuntimeError):
    """An indivisible record group exceeds the configured quick-check request char limit."""

    def __init__(self, *, input_chars: int, question_count: int) -> None:
        super().__init__("Validation review quick-check record group exceeds max request size")
        self.code = "request_too_large"
        self.input_chars = input_chars
        self.question_count = question_count


def _questions_json_chars(questions) -> int:
    return len(json.dumps(questions, ensure_ascii=False))


def _call_request_chars(call: OrderCall) -> int:
    return len(call.input) + _questions_json_chars([question for question, *_ in call.asked])


def _call_max_chunk_request_chars(call: OrderCall) -> int:
    """Exact maximum input + serialized-questions char count across in-call 400-question chunks."""
    input_chars = len(call.input)
    questions = [question for question, *_ in call.asked]
    if not questions:
        return input_chars + 2
    return max(input_chars + _questions_json_chars(part) for part in chunks(questions))


def _build_order_call(records, order, *, request, definition, batch_index=None) -> OrderCall:
    labelled = ordered(records, order)
    return OrderCall(
        order,
        build_input(request, labelled, definition),
        tuple(
            (question, record["record"], key, index)
            for rid, record in labelled if record["asked"]
            for question, key, index in record_questions(rid, record, definition)
        ),
        batch_index=batch_index,
    )


def _record_groups(rendered):
    """Partition rendered records into contiguous groups: leading sub-records plus next asked record.

    Trailing unasked sub-records after the last asked record attach to the preceding group
    so every rendered record stays in some batch. Returns [] when no record is asked.
    """
    groups = []
    current = []
    for record in rendered:
        current.append(record)
        if record["asked"]:
            groups.append(current)
            current = []
    if current and groups:
        groups[-1].extend(current)
    return groups


def _group_size_estimate(group, *, max_rid, definition):
    """Upper-bound (input_chars, questions_chars, question_count) for one record group.

    Using max_rid (e.g., ``R555``) upper-bounds both forward and reversed order renderings,
    since every batch-local label ``R1..RK`` has length <= ``len(max_rid)``.
    """
    input_chars = sum(len(_record_block(max_rid, record, definition)) for record in group)
    if len(group) > 1:
        input_chars += 2 * (len(group) - 1)
    questions = [
        question
        for record in group if record["asked"]
        for question, *_ in record_questions(max_rid, record, definition)
    ]
    # Add 2 chars per question to upper-bound ", " separators between JSON array elements.
    questions_chars = sum(len(json.dumps(question, ensure_ascii=False)) + 2 for question in questions)
    return input_chars, questions_chars, len(questions)


def _partition_record_batches(rendered, *, request, definition, max_request_chars):
    """Pack consecutive record groups into batches within max_request_chars and MAX_QUESTIONS_PER_REQUEST."""
    groups = _record_groups(rendered)
    if len(groups) <= 1:
        return groups

    header_chars = len(build_input(request, [], definition))
    max_rid = f"R{len(rendered)}"

    batches = []
    current_records = []
    current_input_chars = header_chars
    current_questions_chars = 2  # "[]" JSON array wrapper
    current_question_count = 0

    for group in groups:
        group_input_chars, group_q_chars, group_q_count = _group_size_estimate(
            group, max_rid=max_rid, definition=definition
        )
        separator_chars = 2 if current_records else 0
        candidate_chars = (
            current_input_chars + separator_chars + group_input_chars
            + current_questions_chars + group_q_chars
        )
        candidate_questions = current_question_count + group_q_count
        if current_records and (
            candidate_chars > max_request_chars
            or candidate_questions > MAX_QUESTIONS_PER_REQUEST
        ):
            batches.append(current_records)
            current_records = list(group)
            current_input_chars = header_chars + group_input_chars
            current_questions_chars = 2 + group_q_chars
            current_question_count = group_q_count
        else:
            current_records.extend(group)
            current_input_chars += separator_chars + group_input_chars
            current_questions_chars += group_q_chars
            current_question_count = candidate_questions

    if current_records:
        batches.append(current_records)
    return batches


def _question_count_for_records(records, definition) -> int:
    total = 0
    for record in records:
        if not record["asked"]:
            continue
        for question in definition.questions:
            if question.per_validator_answer:
                total += len(validator_indexes(record))
            else:
                total += 1
    return total


def prepare_check(body, *, request, definition=DEFINITION):
    """Inputs and questions for every order; no calls when no record can be asked.

    Every rendered record is numbered in the input; only top-level records get questions.
    Packets that exceed ``VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS`` or
    ``MAX_QUESTIONS_PER_REQUEST`` are split into contiguous record-group batches (keeping
    sub-records attached to their top-level record). Packets that fit in one batch produce
    identical single-batch calls. If an indivisible record group still exceeds the char
    budget in either order after 400-question chunking, raises
    ``QuickCheckBatchTooLargeError`` before any provider request is dispatched.
    """
    from src.lib.openai_agents.config import get_validation_review_quick_check_max_request_chars

    max_chars = get_validation_review_quick_check_max_request_chars()
    records = packet_records(body, definition)
    rendered = rendered_records(records)
    if not any(record["asked"] for record in rendered):
        return PreparedCheck(tuple(records), ())

    if _question_count_for_records(rendered, definition) <= MAX_QUESTIONS_PER_REQUEST:
        single_calls = tuple(
            _build_order_call(rendered, order, request=request, definition=definition)
            for order in definition.orders
        )
        if not single_calls or max(_call_request_chars(call) for call in single_calls) <= max_chars:
            return PreparedCheck(tuple(records), single_calls)

    batches = _partition_record_batches(
        rendered, request=request, definition=definition, max_request_chars=max_chars
    )
    if len(batches) == 1:
        calls = tuple(
            _build_order_call(batches[0], order, request=request, definition=definition)
            for order in definition.orders
        )
    else:
        calls = tuple(
            _build_order_call(
                batch_records, order, request=request, definition=definition, batch_index=batch_index
            )
            for batch_index, batch_records in enumerate(batches)
            for order in definition.orders
        )

    for call in calls:
        if _call_max_chunk_request_chars(call) > max_chars:
            raise QuickCheckBatchTooLargeError(
                input_chars=len(call.input),
                question_count=len(call.asked),
            )
    return PreparedCheck(tuple(records), calls)


async def _ask_order(client, call, cache_key):
    """One order's call: every question about every record, chunked over one shared input."""
    from src.lib.openai_agents.paper_run_budget import (
        admit_paper_run_budget,
        guarded_paper_budget_await,
        raise_if_paper_run_budget_exceeded,
        record_paper_run_quick_check_usage,
    )

    started = perf_counter()
    payloads, requests = [], []
    call_cache_key = (
        f"{cache_key}:{call.order}"
        if call.batch_index is None
        else f"{cache_key}:b{call.batch_index}:{call.order}"
    )
    for part in chunks([question for question, *_ in call.asked]):
        admit_paper_run_budget()
        sent = perf_counter()
        try:
            result = await guarded_paper_budget_await(
                lambda questions=part: client.ask(
                    input_text=call.input,
                    questions=questions,
                    cache_key=call_cache_key,
                )
            )
        except QuickCheckResponseError as error:
            error_usage = getattr(error, "usage", None)
            if error_usage is not None:
                requests.append({
                    "questions": len(part),
                    "latency_ms": round((perf_counter() - sent) * 1000),
                    "usage": error_usage,
                })
                record_paper_run_quick_check_usage(
                    provider=client.provider,
                    model=client.model,
                    usage_totals=error_usage,
                    request_id=getattr(error, "request_id", None),
                )
                raise_if_paper_run_budget_exceeded()
            if requests:
                error._partial_requests = list(requests)  # type: ignore[attr-defined]
            raise
        except Exception as error:
            if requests:
                error._partial_requests = list(requests)  # type: ignore[attr-defined]
            raise
        if not isinstance(result, DecisionsCallResult) or not isinstance(result.answers, list):
            raise QuickCheckResponseError("Decisions response has no answers list")
        record_paper_run_quick_check_usage(
            provider=client.provider,
            model=client.model,
            usage_totals=result.usage,
            request_id=result.request_id,
        )
        raise_if_paper_run_budget_exceeded()
        payloads.append({"answers": result.answers})
        requests.append({"questions": len(part), "latency_ms": round((perf_counter() - sent) * 1000),
                         "usage": result.usage})
    return {"order": call.order, "questions": len(call.asked), "requests": requests,
            "latency_ms": round((perf_counter() - started) * 1000),
            "usage": _sum_usage([req["usage"] for req in requests])}, payloads


async def run_check(prepared, client, *, cache_key):
    """Send each batch's orders concurrently; run batches sequentially to bound concurrency.

    If a batch raises a provider/response error, subsequent batches are skipped so the
    check fails open promptly without spending extra provider requests. Budget exhaustion
    and cancellation propagate immediately.
    """
    from src.lib.openai_agents.paper_run_budget import PaperRunBudgetExceededError

    batches: list[list[tuple[int, OrderCall]]] = []
    by_batch: dict[int | None, list[tuple[int, OrderCall]]] = {}
    for idx, call in enumerate(prepared.calls):
        bucket = by_batch.get(call.batch_index)
        if bucket is None:
            bucket = []
            by_batch[call.batch_index] = bucket
            batches.append(bucket)
        bucket.append((idx, call))

    outcomes: list[Any] = [_BATCH_SKIPPED] * len(prepared.calls)
    for batch in batches:
        batch_outcomes = await asyncio.gather(
            *(_ask_order(client, call, cache_key) for _, call in batch),
            return_exceptions=True,
        )
        for outcome in batch_outcomes:
            if isinstance(outcome, PaperRunBudgetExceededError):
                raise outcome
        for outcome in batch_outcomes:
            if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
                raise outcome
        batch_failed = False
        for (idx, _), outcome in zip(batch, batch_outcomes):
            outcomes[idx] = outcome
            if isinstance(outcome, Exception):
                batch_failed = True
        if batch_failed:
            break
    return outcomes


def _valid_probability(value) -> float | None:
    """Return finite probability in [0, 1], rejecting bools, NaN, inf, and out-of-range numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        return None
    return number


def _parse_answers(call, payloads):
    returned = {}
    for payload in payloads:
        for answer in payload["answers"]:
            if not isinstance(answer, dict) or not isinstance(answer.get("name"), str):
                raise QuickCheckResponseError("Decisions answer has no name")
            name = answer["name"]
            if name in returned:
                raise QuickCheckResponseError("Decisions response has duplicate answer name")
            returned[name] = answer
    answers, refused, missing = {}, [], []
    for question, label, key, index in call.asked:
        answer = returned.get(question["name"])
        unanswered = {"order": call.order, "record": label, "question": key, "validator": index}
        if answer is None:
            missing.append(unanswered)
            continue
        if answer.get("type") == "refusal":
            refused.append(unanswered)
            continue
        slot = answers.setdefault(label, {})
        if question["type"] == "choice":
            raw_probs = answer.get("probabilities")
            if not isinstance(raw_probs, list):
                raise QuickCheckResponseError("Decisions choice answer has invalid probabilities list")
            probabilities = {}
            for item in raw_probs:
                if not isinstance(item, dict) or not isinstance(item.get("value"), str):
                    raise QuickCheckResponseError("Decisions choice entry has no value")
                choice_value = item["value"]
                if choice_value in probabilities:
                    raise QuickCheckResponseError("Decisions choice answer has duplicate choice value")
                probabilities[choice_value] = _valid_probability(item.get("probability"))
            if not all(probabilities.get(choice["value"]) is not None for choice in question["choices"]):
                raise QuickCheckResponseError("Decisions choice answer has invalid or missing probability")
            slot[key] = {choice["value"]: probabilities[choice["value"]] for choice in question["choices"]}
        else:
            probability = _valid_probability(answer.get("probability"))
            if probability is None:
                raise QuickCheckResponseError("Decisions predicate answer has invalid or missing probability")
            if index is None:
                slot[key] = probability
            else:
                slot.setdefault(key, {})[index] = probability
    return answers, refused, missing


def _logged(order_answers, record):
    """One order's answers about one record, with validator answers named as in the packet."""
    view = {}
    for key, value in order_answers.items():
        if isinstance(value, dict) and all(isinstance(index, int) for index in value):
            view[key] = {f"{record['record']}V{index}": probability for index, probability in value.items()}
        else:
            view[key] = value
    return view


def _rounded(scores):
    return {key: round(value, 6) for key, value in scores.items()}


def _rules(definition):
    return {rule.name: {"remove_scope_below": rule.remove_scope_below,
                        "skip_at_least": dict(rule.skip_at_least) if rule.skip_at_least else None}
            for rule in definition.rules}


def summarize(prepared, outcomes, definition=DEFINITION):
    """Average the orders, apply every rule and shape the logged result.

    Multi-batch calls are merged per order into the canonical ``forward`` / ``reversed``
    call summaries. A failed order or batch keeps the completed requests' usage and the
    other order's answers in the result, but the check is failed and no record gets an
    averaged score or a skip or removal.
    """
    calls, by_order, failed_orders, refused, missing, failures = [], {}, set(), [], [], []
    order_pairs: dict[str, list[tuple[OrderCall, Any]]] = {}
    for call, outcome in zip(prepared.calls, outcomes):
        order_pairs.setdefault(call.order, []).append((call, outcome))

    for order, pairs in order_pairs.items():
        dispatched_questions = 0
        requests: list[dict[str, Any]] = []
        latency_ms = 0
        has_latency = False
        order_answers: dict[str, dict[str, Any]] = {}
        order_refused: list[dict[str, Any]] = []
        order_missing: list[dict[str, Any]] = []
        order_failure: Exception | None = None

        for call, outcome in pairs:
            if outcome is _BATCH_SKIPPED:
                continue
            dispatched_questions += len(call.asked)
            if isinstance(outcome, Exception):
                failures.append(outcome)
                if order_failure is None:
                    order_failure = outcome
                partial_requests = getattr(outcome, "_partial_requests", None)
                if partial_requests:
                    requests.extend(partial_requests)
                continue
            summary, payloads = outcome
            requests.extend(summary["requests"])
            latency_ms += summary["latency_ms"]
            has_latency = True
            try:
                answers, batch_refused, batch_missing = _parse_answers(call, payloads)
                for label, record_answers in answers.items():
                    if label in order_answers:
                        raise QuickCheckResponseError(
                            "Decisions response has duplicate packet record label across batches"
                        )
                    order_answers[label] = record_answers
            except QuickCheckResponseError as error:
                failures.append(error)
                if order_failure is None:
                    order_failure = error
                continue
            order_refused.extend(batch_refused)
            order_missing.extend(batch_missing)

        if order_failure is not None:
            failed_orders.add(order)
            entry: dict[str, Any] = {
                "order": order,
                "questions": dispatched_questions,
                "error": _error_summary(order_failure),
            }
            if requests:
                entry["requests"] = requests
                entry["usage"] = _sum_usage([req["usage"] for req in requests])
            if has_latency:
                entry["latency_ms"] = latency_ms
            calls.append(entry)
            if order_answers:
                by_order[order] = order_answers
            refused.extend(order_refused)
            missing.extend(order_missing)
            continue

        calls.append({
            "order": order,
            "questions": dispatched_questions,
            "requests": requests,
            "latency_ms": latency_ms,
            "usage": _sum_usage([req["usage"] for req in requests]),
        })
        by_order[order] = order_answers
        refused.extend(order_refused)
        missing.extend(order_missing)
    rows = []
    routes = {rule.name: {"skip": 0, "remove": 0, "sol": 0} for rule in definition.rules}
    for record in prepared.records:
        label = record["record"]
        answers = {order: by_order[order].get(label, {}) for order in by_order}
        scores = oriented_scores(answers, record, definition) if record["asked"] and not failures else {}
        row = {"record": label, "target_id": record["target_id"], "type": record["type"], "role": record["role"],
               "kind": record["kind"], "routes": {}}
        reasons = {}
        for rule in definition.rules:
            chosen, reason = route(record, scores, rule, definition)
            routes[rule.name][chosen] += 1
            row["routes"][rule.name] = chosen
            if reason is not None:
                reasons[rule.name] = reason
        if reasons:
            row["route_reasons"] = reasons
        if record["asked"]:
            for order in by_order:
                if order not in failed_orders or label in by_order[order]:
                    row[order] = _logged(answers[order], record)
            if not failures:
                row["average"] = _rounded(scores)
        rows.append(row)
    result = {
        "status": "failed" if failures else "partial" if refused or missing else "completed",
        "record_count": len(prepared.records),
        "asked_record_count": sum(1 for record in prepared.records if record["asked"]),
        "rules": _rules(definition),
        "calls": calls,
        "usage": _sum_usage([call["usage"] for call in calls if "usage" in call]),
        "routes": routes,
        "records": rows,
        "refused": refused,
        "missing": missing,
    }
    if failures:
        result["error"] = _error_summary(failures[0])
    return result


def _load_packet(history_scope, episode_id, packet_id):
    """Read the pinned packet body without locking the episode or counting a reviewer read."""
    from src.lib.validation_history import store
    from src.models.sql.validation_review import ValidationReviewEpisode
    from .reads import PACKET_KIND

    with store.SessionLocal() as db:
        episode = db.get(ValidationReviewEpisode, episode_id)
        if episode is None:
            raise store.HistoryAccessError("Admitted review episode unavailable")
        store._artifact(db, episode.artifact_id, history_scope)
        fact = store._fact(db, episode.artifact_id, packet_id, kind=PACKET_KIND)
        if fact.parent_id != episode_id:
            raise store.HistoryConflict("Review packet belongs to another review round")
        return store._content(db, fact)


def _error_summary(error):
    summary = {"type": type(error).__name__}
    status_code = getattr(error, "status_code", None)
    if isinstance(status_code, int):
        summary["status_code"] = status_code
    code = getattr(error, "code", None)
    if isinstance(code, str):
        summary["code"] = code
    input_chars = getattr(error, "input_chars", None)
    if isinstance(input_chars, int) and not isinstance(input_chars, bool):
        summary["input_chars"] = input_chars
    question_count = getattr(error, "question_count", None)
    if isinstance(question_count, int) and not isinstance(question_count, bool):
        summary["question_count"] = question_count
    return summary


def _report_failure(error_type):
    """Report a shadow failure without exposing the original exception or packet."""
    try:
        from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

        report_runtime_exception(
            sanitized_runtime_error("Validation review quick check failed"),
            component="validation_review", operation="quick_check_failed", level="warning",
            context={"exception_type": error_type},
        )
        logger.warning(
            "Validation review quick check failed",
            extra={"event": "review_quick_check_failed", "error_type": error_type,
                   "sentry_skip_event": True},
        )
    except Exception:
        pass  # Reporting a shadow observer's failure must never reach review.


_LOG_RECORD_FIELDS = ("record", "kind", "routes", "route_reasons", "average", "applied_route", "skip_blocked_reason")


def _emit(payload, *, event_type=EVENT_TYPE):
    """One trace event (durable file and Langfuse) and one structured log line.

    The trace event keeps both orders' answers. The log line keeps each
    record's routes and averaged scores, so a large packet stays one
    reasonably sized line. Neither carries quotes, values or request text.
    """
    from src.lib.openai_agents.extraction_trace_events import write_extraction_trace_event

    write_extraction_trace_event(event_type=event_type, output_summary=payload)
    line = {**payload}
    if "records" in payload:
        line["records"] = [{key: row[key] for key in _LOG_RECORD_FIELDS if key in row} for row in payload["records"]]
    log = logger.info if payload["status"] in ("completed", "no_questions") else logger.warning
    log("Validation review quick check " + payload["status"],
        extra={"event": "review_quick_check", "quick_check": line, "sentry_skip_event": True})


def _prepare(context, packet_id, scope, *, provider=None):
    """Off the event loop: read the pinned packet, then build every call and the client."""
    body = _load_packet(context.history_scope, context.episode_id, packet_id)
    request, source = review_request(scope.curator_request, scope.record.metadata.get("execution_context"))
    prepared = prepare_check(body, request=request)
    if not prepared.calls:
        return source, prepared, None
    return source, prepared, _decisions_client(provider) if provider is not None else _decisions_client()


def _prepare_strict_skip(body, curator_request, record):
    """Off the event loop: build every order's call for strict_skip (without opening a client)."""
    request, source = review_request(curator_request, record.metadata.get("execution_context"))
    prepared = prepare_check(body, request=request)
    return source, prepared


def _strict_skip_handles(item, packet_handles):
    """Return (handles, None) if a strict-skip record is structurally eligible, else ([], reason)."""
    if item is None or item.get("record") is None:
        return [], "not_top_level"
    if "source_unavailable" in item:
        return [], "source_unavailable"
    if item.get("role") in SUB_RECORD_ROLES:
        return [], "sub_record"
    review_entries = item.get("review") or []
    if not review_entries:
        return [], "no_review_items"
    handles = []
    seen_units: set[str] = set()
    for entry in review_entries:
        kind = entry.get("review")
        if kind not in {"record", "validator_answer"}:
            return [], str(kind or "ineligible_review_item")
        if "handle" not in entry:
            return [], "multi_component_handles" if "handles" in entry else "missing_handle"
        if "earlier_decision" in entry or "earlier_decisions" in entry:
            return [], "earlier_decision"
        if kind == "validator_answer":
            if entry.get("outcome") is not None:
                return [], "incomplete_validator_outcome"
            if entry.get("status") in UNANSWERED_VALIDATOR_STATES:
                return [], "unanswered_validator"
        handle = entry["handle"]
        if not isinstance(handle, str) or handle not in packet_handles:
            return [], "unknown_handle"
        spec = packet_handles[handle]
        if not isinstance(spec, dict):
            return [], "unknown_handle"
        # A prior defer/revoke/acknowledge_failure leaves review="pending" (so
        # earlier_decision is omitted), but bumps the unit's pinned version > 0.
        if spec.get("expected_version", 0) != 0:
            return [], "prior_decision_version"
        unit_id = spec.get("decision_unit_id")
        if unit_id is not None:
            if unit_id in seen_units:
                return [], "duplicate_decision_unit"
            seen_units.add(unit_id)
        handles.append(handle)
    return handles, None


async def apply_strict_skip(
    context,
    *,
    curator_request,
    record,
    checkpoint_provider,
    advance_work,
) -> dict | None:
    """Run the synchronous pre-reviewer strict_skip gate when enabled.

    Auto-accepts only structurally eligible top-level records routed to
    ``strict == "skip"`` (never auto-removes). Returns the completed review
    outcome when every obligation becomes ready (0 reviewer turns); otherwise
    returns ``None`` so supervisor review runs on whatever remains. Operational
    failures before/during the quick-check commit (except cancellation,
    paper-run budget exhaustion, or an expected review stop) fail open to
    supervisor review; post-commit dependent-validator advancement errors
    propagate untouched.
    """
    from src.lib.openai_agents.benchmark_routing import benchmark_route_plan_active
    from src.lib.openai_agents.config import get_validation_review_quick_check_mode
    from src.lib.openai_agents.paper_run_budget import (
        PaperRunBudgetExceededError,
        raise_if_paper_run_budget_exceeded,
    )
    from . import admission, decisions, reads
    from .admission import ReviewStopped
    from .decisions import ReviewContext

    try:
        mode = get_validation_review_quick_check_mode()
    except Exception as error:
        _report_failure(type(error).__name__)
        return None
    if mode != "strict_skip" or benchmark_route_plan_active():
        return None

    try:
        provider, model = resolve_quick_check_provider_model()
    except Exception as error:
        _report_failure(type(error).__name__)
        return None

    started = perf_counter()
    payload = {
        "packet_id": None,
        "episode_id": context.episode_id,
        "wording_id": DEFINITION.wording_id,
        "provider": provider,
        "model": model,
        "mode": "strict_skip",
        "auto_accepted_record_count": 0,
        "auto_accepted_handle_count": 0,
        "skipped_reviewer": False,
        "decision_id": None,
    }
    committed = False
    try:
        pinned = await asyncio.to_thread(
            reads.pin_review_packet,
            context.history_scope,
            context.episode_id,
            with_deadline=True,
        )
        if pinned is None:
            return None
        packet_id, body, deadline_at = pinned
        payload["packet_id"] = packet_id
        source, prepared = await asyncio.to_thread(
            _prepare_strict_skip, body, curator_request, record
        )
        payload["request_source"] = source
        if not prepared.calls:
            payload.update(
                status="no_questions",
                record_count=len(prepared.records),
                asked_record_count=0,
                calls=[],
                latency_ms=round((perf_counter() - started) * 1000),
            )
            await asyncio.to_thread(_emit, payload, event_type=STRICT_SKIP_EVENT_TYPE)
            return None
        if deadline_at is not None:
            remaining = (deadline_at - admission.now()).total_seconds()
            if remaining <= 0:
                raise ReviewStopped("expired")
        client = await asyncio.to_thread(_decisions_client, provider)
        async with client:
            if deadline_at is not None:
                remaining = (deadline_at - admission.now()).total_seconds()
                if remaining <= 0:
                    raise ReviewStopped("expired")
                try:
                    outcomes = await asyncio.wait_for(
                        run_check(prepared, client, cache_key=packet_id),
                        timeout=remaining,
                    )
                except TimeoutError as error:
                    raise ReviewStopped("expired") from error
            else:
                outcomes = await run_check(prepared, client, cache_key=packet_id)
        summary = await asyncio.to_thread(summarize, prepared, outcomes)
        if summary["status"] == "failed":
            for row in summary["records"]:
                row["applied_route"] = "sol"
            payload.update(summary)
            _report_failure(summary["error"]["type"])
            payload["latency_ms"] = round((perf_counter() - started) * 1000)
            await asyncio.to_thread(_emit, payload, event_type=STRICT_SKIP_EVENT_TYPE)
            return None

        items_by_label = {
            item["record"]: item
            for item in body["records"]
            if item.get("record") is not None
        }
        packet_handles = body.get("handles") or {}
        accepted_records = 0
        accepted_handles: list[str] = []
        for row in summary["records"]:
            if row["routes"].get("strict") == "skip":
                handles, blocked_reason = _strict_skip_handles(
                    items_by_label.get(row["record"]), packet_handles
                )
                if blocked_reason is None:
                    row["applied_route"] = "skip"
                    accepted_records += 1
                    accepted_handles.extend(handles)
                else:
                    row["applied_route"] = "sol"
                    row["skip_blocked_reason"] = blocked_reason
            else:
                row["applied_route"] = "sol"

        payload.update(summary)
        if not accepted_handles:
            payload["latency_ms"] = round((perf_counter() - started) * 1000)
            await asyncio.to_thread(_emit, payload, event_type=STRICT_SKIP_EVENT_TYPE)
            return None

        quick_context = ReviewContext(
            context.history_scope,
            context.episode_id,
            actor_id=actor_id_for_model(model),
            actor_type="agent",
        )
        packet_decisions = [
            {
                "handle": handle,
                "action": "accept",
                "reason": None,
                "absence_assessment": None,
                "unresolved_fields": None,
            }
            for handle in accepted_handles
        ]
        checkpoint_request = await asyncio.to_thread(checkpoint_provider)
        raise_if_paper_run_budget_exceeded()
        saved = await asyncio.to_thread(
            decisions.record_packet_decisions,
            quick_context,
            checkpoint_request=checkpoint_request,
            operation_id=f"quick-check-strict-skip:{packet_id}",
            packet_id=packet_id,
            packet_decisions=packet_decisions,
        )
        payload.update(
            auto_accepted_record_count=accepted_records,
            auto_accepted_handle_count=len(accepted_handles),
            decision_id=saved["decision_id"],
        )
        committed = True
    except (asyncio.CancelledError, PaperRunBudgetExceededError, ReviewStopped):
        raise
    except Exception as error:
        _report_failure(type(error).__name__)
        payload.update(
            status="failed",
            error=_error_summary(error),
            latency_ms=round((perf_counter() - started) * 1000),
        )
        if "records" in payload:
            for row in payload["records"]:
                row["applied_route"] = "sol"
        try:
            await asyncio.to_thread(_emit, payload, event_type=STRICT_SKIP_EVENT_TYPE)
        except Exception:
            pass
        return None

    # Post-commit advancement and status run outside the Luna fail-open block so
    # dependent-validator failures or review stops propagate untouched.
    assert committed
    status = None
    try:
        await advance_work()
        status = await asyncio.to_thread(
            admission.status, context.history_scope, context.episode_id
        )
        payload["skipped_reviewer"] = bool(status["ready"])
    finally:
        payload["latency_ms"] = round((perf_counter() - started) * 1000)
        try:
            await asyncio.to_thread(_emit, payload, event_type=STRICT_SKIP_EVENT_TYPE)
        except Exception:
            pass
    if payload["skipped_reviewer"]:
        return {"output": None, "review": status}
    return None


def _log_cancelled(packet_id):
    try:
        logger.warning("Validation review quick check cancelled", extra={
            "event": "review_quick_check",
            "quick_check": {"packet_id": packet_id, "wording_id": DEFINITION.wording_id, "status": "cancelled"},
            "sentry_skip_event": True})
    except Exception:
        pass  # Best effort while the task is being cancelled.


async def _observe(context, packet_id, scope):
    """Run one check to completion; a review that ends first does not stop it."""
    from src.lib.openai_agents.paper_run_budget import PaperRunBudgetExceededError

    started = perf_counter()
    try:
        provider, model = resolve_quick_check_provider_model()
    except Exception as error:
        _report_failure(type(error).__name__)
        return
    payload = {
        "packet_id": packet_id,
        "wording_id": DEFINITION.wording_id,
        "provider": provider,
        "model": model,
        "mode": "shadow",
    }
    try:
        from .provider import ACTIVE_BUDGET

        # This task runs in its own copy of the reviewer's context. Clearing the
        # review budget there keeps the check from ever being charged to the review.
        ACTIVE_BUDGET.set(None)
        payload["episode_id"] = context.episode_id
        try:
            source, prepared, client = await asyncio.to_thread(
                _prepare, context, packet_id, scope, provider=provider
            )
            payload["request_source"] = source
            if client is None:
                payload.update(status="no_questions", record_count=len(prepared.records), calls=[])
            else:
                async with client:
                    outcomes = await run_check(prepared, client, cache_key=packet_id)
                payload.update(await asyncio.to_thread(summarize, prepared, outcomes))
        except PaperRunBudgetExceededError:
            _log_cancelled(packet_id)
            return
        except Exception as error:
            payload.update(status="failed", error=_error_summary(error))
        if payload["status"] == "failed":
            _report_failure(payload["error"]["type"])
        payload["latency_ms"] = round((perf_counter() - started) * 1000)
        await asyncio.to_thread(_emit, payload)
    except PaperRunBudgetExceededError:
        _log_cancelled(packet_id)
    except asyncio.CancelledError:
        _log_cancelled(packet_id)
        raise
    except Exception as error:
        _report_failure(type(error).__name__)
