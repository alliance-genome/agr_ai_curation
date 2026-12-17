"""Shadow Decisions quick check: trial input, two-order averaging, three rules, and no effect on review."""
import asyncio
import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from openai import AsyncOpenAI

from src.lib.validation_history.store import HistoryScope
from src.lib.validation_review import quick_check
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.decisions_transport import DecisionsCallResult, OpenAIDecisionsTransport

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "validation_review"
QUESTION = "What transgenic flies are used in the publication?"
SCOPE = HistoryScope("owner", "00000000-0000-0000-0000-000000000001", "session")
RULES = {rule.name: rule for rule in quick_check.DEFINITION.rules}
PAGE = {"packet_id": "packet-1"}


def _packet(validators=True):
    """Tonight's T58 packet; R1 also carries a failed and a resolved validator answer."""
    packet = json.loads((FIXTURES / "quick_check_packet_t58.json").read_text())
    if validators:
        packet["records"][0]["review"] += [
            {"review": "validator_answer", "handle": "D7", "validator": "gene_validator", "field": "gene",
             "outcome": "failed"},
            {"review": "validator_answer", "handle": "D8", "validator": "gene_validator", "field": "gene",
             "status": "resolved", "values": {"curie": "FB:FBgn0259685"}, "explanation": "Exact symbol match."},
        ]
    return packet


def _golden():
    return json.loads((FIXTURES / "quick_check_t58_v6_golden.json").read_text())


def _answers(questions, overrides=None, default=None):
    """Answer every question: scope and validator yes, negated questions no, choice accept."""
    overrides = overrides or {}
    answers = []
    for question in questions:
        name = question["name"]
        if question["type"] == "choice":
            accept = overrides.get(name, 0.9)
            answers.append({"type": "choice", "name": name, "choice": "accept", "confidence": accept,
                            "probabilities": [{"value": "accept", "probability": accept},
                                              {"value": "remove_out_of_scope", "probability": 0.0},
                                              {"value": "needs_review", "probability": round(1 - accept, 6)}]})
            continue
        negated = name.startswith(("sup_neg", "own_neg"))
        probability = overrides.get(name, default if default is not None else (0.0 if negated else 1.0))
        answers.append({"type": "predicate", "name": name, "probability": probability})
    return answers


class FakeDecisions:
    """The Decisions endpoint behind a mocked HTTP transport; records every request body."""

    def __init__(self):
        self.requests = []
        self.clients = []
        self.respond = lambda body: {"answers": _answers(body["questions"]),
                                     "usage": {"input_tokens": 3000, "output_tokens": 0,
                                               "input_tokens_details": {"cached_tokens": 1000,
                                                                        "cache_write_tokens": 500}}}

    async def handler(self, request):
        body = json.loads(request.content)
        self.requests.append({"url": str(request.url), "body": body})
        response = self.respond(body)
        if asyncio.iscoroutine(response):
            response = await response
        if isinstance(response, httpx2.Response):
            return response
        return httpx2.Response(200, json=response)

    def client(self, provider=None):
        del provider
        client = AsyncOpenAI(api_key="test-placeholder", base_url="https://decisions.test/v1", max_retries=0,
                             http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler)))
        self.clients.append(client)
        return OpenAIDecisionsTransport(client)

    def order(self, order):
        return [sent for sent in self.requests if sent["body"]["prompt_cache_key"].endswith(":" + order)]


@pytest.fixture
def decisions(monkeypatch):
    fake = FakeDecisions()
    monkeypatch.setattr(quick_check, "_decisions_client", fake.client)
    return fake


@pytest.fixture
def captured(monkeypatch):
    sink = SimpleNamespace(events=[], reports=[])
    monkeypatch.setattr("src.lib.openai_agents.extraction_trace_events.write_extraction_trace_event",
                        lambda **kwargs: sink.events.append(kwargs))
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception",
                        lambda exc, **kwargs: sink.reports.append((exc, kwargs)) or True)
    return sink


def _assert_failure_report(captured, error_type):
    [(exc, kwargs)] = captured.reports
    assert str(exc) == "Validation review quick check failed"
    assert exc.__traceback__ is not None
    assert exc.__cause__ is None and exc.__context__ is None
    assert kwargs == {"component": "validation_review", "operation": "quick_check_failed", "level": "warning",
                      "context": {"exception_type": error_type}}


async def _check(fake, packet, *, cache_key="p"):
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    async with fake.client() as client:
        outcomes = await quick_check.run_check(prepared, client, cache_key=cache_key)
    return quick_check.summarize(prepared, outcomes)


async def _drain():
    while quick_check._RUNNING:
        await asyncio.gather(*list(quick_check._RUNNING))


def _context():
    return ReviewContext(SCOPE, "episode-1", "reviewer")


def _source(metadata=None):
    """The saved extraction record under review; only its metadata is read."""
    return SimpleNamespace(metadata=metadata or {})


def test_both_orders_render_exactly_as_the_trial_did():
    records = quick_check.rendered_records(quick_check.packet_records(_packet()))
    golden = _golden()
    for order in (quick_check.FORWARD, quick_check.REVERSED):
        labelled = quick_check.ordered(records, order)
        assert {rid: record["record"] for rid, record in labelled} == golden[order]["labels"]
        assert quick_check.build_input(QUESTION, labelled) == golden[order]["input"]
        questions = [question for rid, record in labelled
                     for question, *_ in quick_check.record_questions(rid, record)]
        assert questions == golden[order]["questions"]


def test_definition_is_one_versioned_set():
    definition = quick_check.DEFINITION
    assert definition.wording_id == "v6-shadow"
    assert [question.key for question in definition.questions] == [
        "scope_lenient", "sup_neg", "own_neg", "val_entity", "choice3"]
    assert [question.key for question in definition.questions if question.negated] == ["sup_neg", "own_neg"]
    assert definition.orders == ("forward", "reversed")
    assert {rule.name: (rule.remove_scope_below, rule.skip_at_least) for rule in definition.rules} == {
        "removal_only": (0.5, None),
        "balanced": (0.3, (("scope_lenient", 0.8), ("sup_neg", 0.8), ("own_neg", 0.9), ("val_entity", 0.8))),
        "strict": (0.3, (("scope_lenient", 0.8), ("sup_neg", 0.8), ("own_neg", 0.9), ("val_entity", 0.8),
                         ("choice3:accept", 0.5))),
    }


@pytest.mark.parametrize("curator,context,expected", [
    (QUESTION, {"source_kind": "chat", "executed_query": "Extract reagents."}, (QUESTION, "curator_request")),
    (QUESTION, None, (QUESTION, "curator_request")),
    ("Task Instructions: run the step", {"source_kind": "flow", "executed_query": "Extract reagents."},
     ("Extract reagents.", "delegation")),
    ("", {"source_kind": "chat", "executed_query": "Extract reagents."}, ("Extract reagents.", "delegation")),
    ("Task Instructions: run the step", {"source_kind": "flow"}, ("Task Instructions: run the step", "curator_request")),
    (None, None, (None, "none")),
])
def test_request_text_follows_the_calibration_rule(curator, context, expected):
    assert quick_check.review_request(curator, context) == expected


def test_long_request_text_is_cut_like_the_calibration_input():
    text, _ = quick_check.review_request("x" * 3001, None)
    assert text == "x" * 3000 + " [truncated]"
    assert '"(no request text recorded)"' in quick_check.build_input(None, [])


def _record(*, kind="object", validators=()):
    role = {"object": None, "claim": None, "sub_record": "validated_reference"}[kind]
    record_type = "generic_claim" if kind == "claim" else "generic_object"
    record = {"record": "R1", "target_id": "t1", "type": record_type, "role": role, "source_available": True,
              "values": {}, "evidence": [],
              "validators": [{"validator": "v", "field": "f", "status": status, "values": None, "explanation": None}
                             for status in validators]}
    record["kind"] = quick_check.record_kind(record)
    return record


def _orders(forward, reversed_=None):
    """Per-order answers in the shape summarize collects them."""
    return {"forward": forward, "reversed": forward if reversed_ is None else reversed_}


GOOD = {"scope_lenient": 1.0, "sup_neg": 0.0, "own_neg": 0.0, "choice3": {"accept": 0.9, "remove_out_of_scope": 0.0,
                                                                          "needs_review": 0.1}}


def _routes(record, answers):
    scores = quick_check.oriented_scores(answers, record)
    return {name: quick_check.route(record, scores, rule) for name, rule in RULES.items()}


def test_orders_are_averaged_and_negated_questions_turned_around():
    record = _record(validators=("resolved", "failed", "ambiguous"))
    forward = {**GOOD, "scope_lenient": 0.95, "sup_neg": 0.1, "own_neg": 0.04, "val_entity": {1: 0.9, 3: 0.7}}
    reverse = {**GOOD, "scope_lenient": 0.12, "sup_neg": 0.3, "own_neg": 0.0, "val_entity": {1: 0.8, 3: 0.95},
               "choice3": {"accept": 0.4, "remove_out_of_scope": 0.2, "needs_review": 0.4}}
    scores = quick_check.oriented_scores(_orders(forward, reverse), record)
    assert scores == pytest.approx({"scope_lenient": 0.535, "sup_neg": 0.8, "own_neg": 0.98, "val_entity": 0.825,
                                    "choice3:accept": 0.65, "choice3:remove_out_of_scope": 0.1,
                                    "choice3:needs_review": 0.25})
    assert _routes(record, _orders(forward, reverse)) == {
        "removal_only": ("sol", None), "balanced": ("sol", None), "strict": ("sol", None)}


@pytest.mark.parametrize("change,expected", [
    ({}, {"removal_only": "sol", "balanced": "skip", "strict": "skip"}),
    ({"scope_lenient": 0.49}, {"removal_only": "remove", "balanced": "sol", "strict": "sol"}),
    ({"scope_lenient": 0.5}, {"removal_only": "sol", "balanced": "sol", "strict": "sol"}),
    ({"scope_lenient": 0.29}, {"removal_only": "remove", "balanced": "remove", "strict": "remove"}),
    ({"scope_lenient": 0.3}, {"removal_only": "remove", "balanced": "sol", "strict": "sol"}),
    ({"scope_lenient": 0.8, "sup_neg": 0.2, "own_neg": 0.1, "val_entity": {1: 0.8}},
     {"removal_only": "sol", "balanced": "skip", "strict": "skip"}),
    ({"scope_lenient": 0.79}, {"removal_only": "sol", "balanced": "sol", "strict": "sol"}),
    ({"sup_neg": 0.21}, {"removal_only": "sol", "balanced": "sol", "strict": "sol"}),
    ({"own_neg": 0.11}, {"removal_only": "sol", "balanced": "sol", "strict": "sol"}),
    ({"val_entity": {1: 0.79}}, {"removal_only": "sol", "balanced": "sol", "strict": "sol"}),
    ({"choice3": {"accept": 0.49, "remove_out_of_scope": 0.0, "needs_review": 0.51}},
     {"removal_only": "sol", "balanced": "skip", "strict": "sol"}),
    ({"choice3": {"accept": 0.5, "remove_out_of_scope": 0.0, "needs_review": 0.5}},
     {"removal_only": "sol", "balanced": "skip", "strict": "skip"}),
])
def test_three_rules_at_their_thresholds(change, expected):
    record = _record(validators=("resolved",))
    answers = {**GOOD, "val_entity": {1: 1.0}, **change}
    assert {name: route for name, (route, _) in _routes(record, _orders(answers)).items()} == expected


def test_a_record_without_validator_answers_needs_none_to_skip():
    record = _record(validators=("failed",))
    assert {name: route for name, (route, _) in _routes(record, _orders(GOOD)).items()} == {
        "removal_only": "sol", "balanced": "skip", "strict": "skip"}


def test_claims_are_never_removed_and_sub_records_never_leave_the_supervisor():
    claim = _record(kind="claim")
    assert _routes(claim, _orders({**GOOD, "scope_lenient": 0.0}))["removal_only"] == ("sol", None)
    assert _routes(claim, _orders(GOOD))["balanced"] == ("skip", None)
    sub_record = _record(kind="sub_record")
    for answers in ({**GOOD, "scope_lenient": 0.0}, GOOD):
        assert set(_routes(sub_record, _orders(answers)).values()) == {("sol", "sub_record")}


def test_an_answer_missing_in_either_order_never_removes_or_skips():
    record = _record(validators=("resolved",))
    forward = {**GOOD, "scope_lenient": 0.0, "val_entity": {1: 1.0}}
    reverse = {key: value for key, value in forward.items() if key != "scope_lenient"}
    assert _routes(record, _orders(forward, reverse)) == {
        "removal_only": ("sol", "unanswered"), "balanced": ("sol", "unanswered"), "strict": ("sol", "unanswered")}
    reverse = {**GOOD, "val_entity": {}}
    assert _routes(record, _orders({**GOOD, "val_entity": {1: 1.0}}, reverse))["balanced"] == ("sol", "unanswered")


def test_only_the_platform_reference_roles_are_sub_records():
    packet = _packet(validators=False)
    packet["records"][0]["role"] = "curatable_unit"
    packet["records"][1]["role"] = "validated_reference"
    packet["records"][2]["type"] = "generic_claim"
    packet["records"][3]["role"] = "generic_proxy_object"
    packet["records"][4]["role"] = "metadata_only"
    packet["records"][5]["role"] = "supporting_reference"
    packet["records"].append({**copy.deepcopy(packet["records"][0]), "record": "R7", "role": "evidence_quote"})
    packet["records"].append({"record": None, "review": [{"review": "waiting", "codes": ["global"]}]})
    records = quick_check.packet_records(packet)
    assert [(record["record"], record["kind"]) for record in records] == [
        ("R1", "object"), ("R2", "sub_record"), ("R3", "claim"), ("R4", "object"), ("R5", "sub_record"),
        ("R6", "sub_record"), ("R7", "object")]


@pytest.mark.asyncio
async def test_check_asks_both_orders_at_once_and_logs_every_rule(decisions):
    both_sent = asyncio.Event()
    golden = _golden()

    async def respond(body):
        if len(decisions.requests) == 2:
            both_sent.set()
        await asyncio.wait_for(both_sent.wait(), timeout=5)
        overrides = {}
        if body["prompt_cache_key"].endswith(":forward"):
            overrides = {"scope_lenient__R4": 0.0, "scope_lenient__R6": 0.03, "own_neg__R5": 0.5}
        else:  # R6 is R1 here, and R4 is R3
            overrides = {"scope_lenient__R3": 0.01, "scope_lenient__R1": 0.0, "own_neg__R2": 0.5}
        return {"answers": _answers(body["questions"], overrides),
                "usage": {"input_tokens": 3000, "output_tokens": 0}}

    decisions.respond = respond
    packet = _packet()
    result = await _check(decisions, packet, cache_key=packet["packet_id"])

    for order in ("forward", "reversed"):
        [sent] = decisions.order(order)
        assert sent["url"] == "https://decisions.test/v1/decisions"
        assert sent["body"]["model"] == "gpt-6-luna"
        assert sent["body"]["prompt_cache_key"] == packet["packet_id"] + ":" + order
        assert sent["body"]["input"] == golden[order]["input"]
        assert sent["body"]["questions"] == golden[order]["questions"]
    assert result["status"] == "completed"
    assert [call["order"] for call in result["calls"]] == ["forward", "reversed"]
    assert all(call["usage"] == {"input": 3000, "cached_input": 0, "cache_write_input": 0, "output": 0}
               for call in result["calls"])
    assert result["usage"]["input"] == 6000
    assert result["routes"] == {"removal_only": {"skip": 0, "remove": 2, "sol": 4},
                                "balanced": {"skip": 3, "remove": 2, "sol": 1},
                                "strict": {"skip": 3, "remove": 2, "sol": 1}}
    rows = {row["record"]: row for row in result["records"]}
    assert rows["R4"]["routes"] == {"removal_only": "remove", "balanced": "remove", "strict": "remove"}
    assert rows["R5"]["routes"]["balanced"] == "sol" and rows["R5"]["average"]["own_neg"] == 0.5
    r1 = rows["R1"]
    assert r1["forward"]["val_entity"] == {"R1V2": 1.0} and r1["reversed"]["val_entity"] == {"R1V2": 1.0}
    assert r1["forward"]["choice3"] == {"accept": 0.9, "remove_out_of_scope": 0.0, "needs_review": 0.1}
    assert r1["average"] == {"scope_lenient": 1.0, "sup_neg": 1.0, "own_neg": 1.0, "val_entity": 1.0,
                             "choice3:accept": 0.9, "choice3:remove_out_of_scope": 0.0, "choice3:needs_review": 0.1}
    assert r1["routes"] == {"removal_only": "sol", "balanced": "skip", "strict": "skip"}
    assert rows["R6"]["forward"]["scope_lenient"] == 0.03 and rows["R6"]["reversed"]["scope_lenient"] == 0.0
    assert result["rules"]["strict"]["skip_at_least"]["choice3:accept"] == 0.5


@pytest.mark.asyncio
async def test_more_than_400_questions_are_split_into_record_batches(decisions):
    packet = _packet(validators=False)
    template = packet["records"][0]
    packet["records"] = [{**copy.deepcopy(template), "record": f"R{index}", "target_id": f"t{index}"}
                         for index in range(1, 102)]
    result = await _check(decisions, packet, cache_key="packet-big")

    for order in ("forward", "reversed"):
        sent = decisions.order(order)
        assert [len(item["body"]["questions"]) for item in sent] == [400, 4]
        # Each batch carries only its own records instead of resending all 101 records.
        assert len({item["body"]["input"] for item in sent}) == 2
        assert [item["body"]["prompt_cache_key"] for item in sent] == [
            f"packet-big:b0:{order}",
            f"packet-big:b1:{order}",
        ]
        assert sum(len(item["body"]["questions"]) for item in sent) == 404
    assert [call["order"] for call in result["calls"]] == ["forward", "reversed"]
    assert len(result["calls"][0]["requests"]) == 2
    assert len(result["calls"][1]["requests"]) == 2
    assert result["routes"]["balanced"] == {"skip": 101, "remove": 0, "sol": 0}


@pytest.mark.asyncio
async def test_single_indivisible_group_over_400_questions_chunks_within_one_call(decisions):
    packet = _packet(validators=False)
    record = copy.deepcopy(packet["records"][0])
    record["review"] += [
        {"review": "validator_answer", "handle": f"V{i}", "validator": "gene_validator",
         "field": f"gene_{i}", "status": "resolved", "values": {"curie": f"FB:FBgn{i:07d}"}}
        for i in range(1, 401)
    ]
    packet["records"] = [record]
    result = await _check(decisions, packet, cache_key="packet-single-404")

    for order in ("forward", "reversed"):
        sent = decisions.order(order)
        assert [len(item["body"]["questions"]) for item in sent] == [400, 4]
        assert len({item["body"]["input"] for item in sent}) == 1
        assert [item["body"]["prompt_cache_key"] for item in sent] == [
            f"packet-single-404:{order}",
            f"packet-single-404:{order}",
        ]
        names = [question["name"] for item in sent for question in item["body"]["questions"]]
        assert len(names) == len(set(names)) == 404
    assert len(result["calls"][0]["requests"]) == 2
    assert result["routes"]["balanced"] == {"skip": 1, "remove": 0, "sol": 0}


@pytest.mark.asyncio
async def test_refused_questions_leave_the_record_with_the_supervisor(decisions, captured, monkeypatch):
    def respond(body):
        answers = _answers(body["questions"])
        if body["prompt_cache_key"].endswith(":reversed"):
            answers = [{"type": "refusal", "name": answer["name"]} if answer["name"] == "sup_neg__R6" else answer
                       for answer in answers]
        return {"answers": answers, "usage": {"input_tokens": 10}}

    decisions.respond = respond
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    result = event["output_summary"]
    assert captured.reports == []
    assert result["status"] == "partial"
    assert result["refused"] == [{"order": "reversed", "record": "R1", "question": "sup_neg", "validator": None}]
    assert result["missing"] == []
    r1 = next(row for row in result["records"] if row["record"] == "R1")
    assert r1["routes"] == {"removal_only": "sol", "balanced": "sol", "strict": "sol"}
    assert r1["route_reasons"] == {"balanced": "unanswered", "strict": "unanswered"}
    assert "sup_neg" not in r1["reversed"] and "sup_neg" not in r1["average"]


@pytest.mark.asyncio
async def test_one_failed_order_fails_the_check_and_keeps_the_other_order(decisions):
    def respond(body):
        if body["prompt_cache_key"].endswith(":reversed"):
            return httpx2.Response(429, json={"error": {"message": "slow down", "code": "rate_limit_exceeded"}})
        return {"answers": _answers(body["questions"]), "usage": {"input_tokens": 10}}

    decisions.respond = respond
    result = await _check(decisions, _packet())
    assert len(decisions.requests) == 2
    assert result["status"] == "failed"
    error = {"type": "RateLimitError", "status_code": 429, "code": "rate_limit_exceeded"}
    assert result["error"] == error
    forward, reverse = result["calls"]
    assert forward["order"] == "forward" and forward["usage"]["input"] == 10 and "error" not in forward
    assert reverse == {"order": "reversed", "questions": 25, "error": error}
    assert result["usage"]["input"] == 10
    r1 = result["records"][0]
    assert r1["forward"]["scope_lenient"] == 1.0 and r1["forward"]["val_entity"] == {"R1V2": 1.0}
    assert "reversed" not in r1 and "average" not in r1
    assert r1["routes"] == {"removal_only": "sol", "balanced": "sol", "strict": "sol"}
    assert r1["route_reasons"] == {"removal_only": "unanswered", "balanced": "unanswered", "strict": "unanswered"}
    assert result["routes"]["balanced"] == {"skip": 0, "remove": 0, "sol": 6}


@pytest.mark.asyncio
async def test_missing_answers_name_the_packet_record_and_question(decisions, captured, monkeypatch):
    def respond(body):
        answers = _answers(body["questions"])
        if body["prompt_cache_key"].endswith(":reversed"):  # packet R1 is R6 in this order
            answers = [answer for answer in answers if answer["name"] != "val_entity__R6V2"]
        return {"answers": answers, "usage": {"input_tokens": 10}}

    decisions.respond = respond
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    result = event["output_summary"]
    assert captured.reports == []
    assert result["status"] == "partial"
    assert result["missing"] == [{"order": "reversed", "record": "R1", "question": "val_entity", "validator": 2}]
    r1 = result["records"][0]
    assert r1["routes"] == {"removal_only": "sol", "balanced": "sol", "strict": "sol"}
    assert r1["route_reasons"] == {"balanced": "unanswered", "strict": "unanswered"}


@pytest.mark.asyncio
async def test_a_defect_in_one_order_is_reported_and_the_other_kept(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    ask_order = quick_check._ask_order

    async def broken_reverse(client, call, cache_key):
        if call.order == "reversed":
            raise TypeError("defect")
        return await ask_order(client, call, cache_key)

    monkeypatch.setattr(quick_check, "_ask_order", broken_reverse)
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["status"] == "failed" and payload["error"] == {"type": "TypeError"}
    assert [call.get("error") for call in payload["calls"]] == [None, {"type": "TypeError"}]
    _assert_failure_report(captured, "TypeError")


@pytest.mark.asyncio
async def test_packet_without_records_makes_no_call(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    packet = {"packet_id": "p", "evidence": {}, "records": [{"record": None, "review": []}]}
    assert quick_check.prepare_check(packet, request=QUESTION).calls == ()
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: packet)
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    assert event["output_summary"]["status"] == "no_questions"
    assert decisions.requests == [] and decisions.clients == []


def test_record_without_its_saved_source_is_not_asked_and_stays_with_the_supervisor():
    packet = _packet(validators=False)
    packet["records"][2] = {"record": "R3", "target_id": "t3", "source_unavailable": "History conflict",
                            "review": [{"review": "record", "handle": "D3"}]}
    records = quick_check.packet_records(packet)
    asked = quick_check.rendered_records(records)
    assert [record["record"] for record in asked] == ["R1", "R2", "R4", "R5", "R6"]
    assert [rid for rid, _ in quick_check.ordered(asked, "forward")] == ["R1", "R2", "R3", "R4", "R5"]
    assert quick_check.route(records[2], {}, RULES["balanced"]) == ("sol", "source_unavailable")


@pytest.mark.asyncio
async def test_shadow_check_logs_one_trace_event_per_fresh_packet(decisions, captured, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=quick_check.__name__)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    loads = []
    monkeypatch.setattr(quick_check, "_load_packet",
                        lambda scope, episode, packet: loads.append((scope, episode, packet)) or _packet())
    metadata = {"execution_context": {"source_kind": "chat", "executed_query": "Extract transgenic fly stocks."}}
    with quick_check.review_scope(QUESTION, _source(metadata)):
        quick_check.packet_pinned(_context(), PAGE)
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    assert loads == [(SCOPE, "episode-1", "packet-1")]
    assert len(decisions.requests) == 2
    [event] = captured.events
    assert event["event_type"] == "review_quick_check.shadow"
    payload = event["output_summary"]
    assert {key: payload[key] for key in ("packet_id", "episode_id", "wording_id", "provider", "model", "mode",
                                          "status", "request_source")} == {
        "packet_id": "packet-1", "episode_id": "episode-1", "wording_id": "v6-shadow", "provider": "openai",
        "model": "gpt-6-luna", "mode": "shadow", "status": "completed", "request_source": "curator_request"}
    assert all(call["latency_ms"] >= 0 and call["usage"]["input"] == 3000 for call in payload["calls"])
    assert decisions.requests[0]["body"]["input"].startswith(
        'A curator asked an AI curation assistant this request about one publication:\n"' + QUESTION + '"')
    assert captured.reports == []
    [line] = [record for record in caplog.records if getattr(record, "event", None) == "review_quick_check"]
    assert line.levelname == "INFO" and line.quick_check["routes"] == payload["routes"]
    assert set(line.quick_check["records"][0]) == {"record", "kind", "routes", "average"}
    assert payload["records"][0]["target_id"] == "cafa5538-3de0-48ba-a2c2-bdf1d8912198"


@pytest.mark.asyncio
async def test_mode_off_makes_no_call(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "off")
    load = Mock()
    monkeypatch.setattr(quick_check, "_load_packet", load)
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    assert not quick_check._RUNNING and decisions.requests == [] and captured.events == []
    load.assert_not_called()


@pytest.mark.asyncio
async def test_default_mode_is_strict_skip_and_does_not_fire_shadow_observer(decisions, captured, monkeypatch):
    from src.lib.openai_agents.config import get_validation_review_quick_check_mode

    monkeypatch.delenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", raising=False)
    assert get_validation_review_quick_check_mode() == "strict_skip"
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    assert decisions.requests == [] and captured.events == []


@pytest.mark.asyncio
async def test_review_without_a_bound_scope_is_not_checked(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    quick_check.packet_pinned(_context(), PAGE)
    await _drain()
    assert decisions.requests == [] and captured.events == []


@pytest.mark.asyncio
async def test_provider_failure_reports_once_for_both_orders(decisions, captured, monkeypatch, caplog):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    decisions.respond = lambda body: httpx2.Response(
        503, json={"error": {"message": "fake sensitive provider text", "type": "server_error", "code": "server_overloaded"}})
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["status"] == "failed"
    error = {"type": "InternalServerError", "status_code": 503, "code": "server_overloaded"}
    assert payload["error"] == error
    assert [call["error"] for call in payload["calls"]] == [error, error]
    assert payload["usage"] is None
    assert all(set(row) & {"forward", "reversed", "average"} == set() for row in payload["records"])
    assert payload["routes"]["balanced"] == {"skip": 0, "remove": 0, "sol": 6}
    _assert_failure_report(captured, "InternalServerError")
    assert "fake sensitive" not in repr(captured.reports)
    warnings = [record for record in caplog.records if record.name == quick_check.__name__]
    assert warnings and all(record.sentry_skip_event for record in warnings)
    assert "fake sensitive" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{"bad": "fake sensitive body"}, {"answers": [{"name": 42}]}])
async def test_malformed_response_reports_once(decisions, captured, monkeypatch, response):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    decisions.respond = lambda body: response
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    assert event["output_summary"]["status"] == "failed"
    _assert_failure_report(captured, "QuickCheckResponseError")


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_fails", [False, True])
async def test_missing_credentials_preserve_failed_diagnostic(captured, monkeypatch, capture_fails):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    monkeypatch.setattr("src.lib.openai_agents.config.get_api_key", lambda provider: None)
    if capture_fails:
        capture = Mock(side_effect=RuntimeError("capture unavailable"))
        monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", capture)
    with quick_check.review_scope(QUESTION, _source()):
        assert quick_check.packet_pinned(_context(), PAGE) is None
        await _drain()
    [event] = captured.events
    assert event["output_summary"]["status"] == "failed"
    assert event["output_summary"]["error"] == {"type": "QuickCheckUnavailable"}
    if capture_fails:
        capture.assert_called_once()
    else:
        _assert_failure_report(captured, "QuickCheckUnavailable")


@pytest.mark.asyncio
async def test_unexpected_failure_reports_without_content_and_without_effect(captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")

    def broken(*args):
        raise KeyError("curator note: fake sensitive transgenic stock text")

    monkeypatch.setattr(quick_check, "_load_packet", broken)
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    assert event["output_summary"]["status"] == "failed"
    assert event["output_summary"]["error"] == {"type": "KeyError"}
    _assert_failure_report(captured, "KeyError")
    assert "fake sensitive" not in repr(captured)


@pytest.mark.asyncio
async def test_invalid_mode_is_reported_and_never_raised(captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "on")
    with quick_check.review_scope(QUESTION, _source()):
        assert quick_check.packet_pinned(_context(), PAGE) is None
    _assert_failure_report(captured, "ValueError")


def _read_tool(context):
    from src.lib.validation_review.tools import create_tools

    return next(tool for tool in create_tools(context, checkpoint_provider=Mock()) if tool.name == "read_review_packet")


async def _invoke(tool, arguments):
    from agents.tool_context import ToolContext

    text = json.dumps(arguments)
    return await tool.on_invoke_tool(
        ToolContext(context=None, tool_name=tool.name, tool_call_id="read", tool_arguments=text), text)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "provider_failure", "observer_defect"])
async def test_reviewer_packet_read_is_unchanged_by_the_shadow_check(outcome, decisions, captured, monkeypatch):
    from src.lib.validation_review import reads

    page = {"packet_id": "packet-1", "page": 1, "pages": 1, "next_page": None, "ready": False,
            "record_count": 6, "answer_count": 0, "decision_count": 6,
            "records": _packet()["records"], "evidence": _packet()["evidence"]}
    calls = []
    monkeypatch.setattr(reads, "review_packet", lambda *args, **kwargs: calls.append((args, kwargs)) or
                        copy.deepcopy(page))
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    if outcome == "provider_failure":
        decisions.respond = lambda body: httpx2.Response(500, json={"error": {"message": "boom"}})
    elif outcome == "observer_defect":
        monkeypatch.setattr(quick_check, "prepare_check", Mock(side_effect=TypeError("defect")))
    tool = _read_tool(_context())
    with quick_check.review_scope(QUESTION, _source()):
        first = await _invoke(tool, {})
        second = await _invoke(tool, {"packet_id": "packet-1", "page": 1})
        await _drain()
    assert first == page and second == page
    assert calls == [((SCOPE, "episode-1"), {"packet_id": None, "page": None, "check_followup": None}),
                     ((SCOPE, "episode-1"), {"packet_id": "packet-1", "page": 1, "check_followup": None})]
    [event] = captured.events
    assert event["output_summary"]["status"] == ("completed" if outcome == "completed" else "failed")
    assert len(decisions.requests) == (0 if outcome == "observer_defect" else 2)


@pytest.mark.asyncio
async def test_reviewer_packet_read_does_not_wait_for_the_check(decisions, captured, monkeypatch):
    from src.lib.validation_review import reads

    release = asyncio.Event()
    run_check = quick_check.run_check

    async def slow_check(prepared, client, *, cache_key):
        await release.wait()
        return await run_check(prepared, client, cache_key=cache_key)

    monkeypatch.setattr(reads, "review_packet", lambda *args, **kwargs: {"packet_id": "packet-1"})
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    monkeypatch.setattr(quick_check, "run_check", slow_check)
    with quick_check.review_scope(QUESTION, _source()):
        result = await asyncio.wait_for(_invoke(_read_tool(_context()), {}), timeout=5)
        assert result == {"packet_id": "packet-1"} and captured.events == []
        release.set()
        await _drain()
    assert captured.events[0]["output_summary"]["status"] == "completed"


@pytest.mark.asyncio
async def test_binding_a_scope_reads_nothing_and_a_bad_record_only_fails_the_check(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    with quick_check.review_scope(QUESTION, object()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    assert event["output_summary"]["status"] == "failed"
    assert event["output_summary"]["error"] == {"type": "AttributeError"}
    assert decisions.requests == [] and len(captured.reports) == 1


@pytest.mark.asyncio
async def test_the_check_is_never_charged_to_the_review_budget(decisions, captured, monkeypatch):
    from src.lib.validation_review.provider import ACTIVE_BUDGET, ExecutionBudget, budget_scope

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    seen = []
    run_check = quick_check.run_check

    async def check(prepared, client, *, cache_key):
        seen.append(ACTIVE_BUDGET.get())
        return await run_check(prepared, client, cache_key=cache_key)

    monkeypatch.setattr(quick_check, "run_check", check)
    budget = ExecutionBudget(SCOPE, "episode-1", "reviewer_tokens", True, reviewer_agent_id="reviewer")
    with budget_scope(budget), quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
        assert ACTIVE_BUDGET.get() is budget
    assert seen == [None]


@pytest.mark.asyncio
async def test_a_page_without_a_packet_id_is_reported_and_never_raised(captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    with quick_check.review_scope(QUESTION, _source()):
        assert quick_check.packet_pinned(_context(), {}) is None
        await _drain()
    _assert_failure_report(captured, "KeyError")
    assert captured.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_stop", [False, True])
async def test_cancelling_a_check_mid_call_closes_the_client_and_lets_nothing_escape(
        decisions, captured, monkeypatch, caplog, batch_stop):
    from src.lib.batch.cancellation import DocumentCancellation, current_document

    caplog.set_level(logging.INFO, logger=quick_check.__name__)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    never = asyncio.Event()

    async def hang(body):
        await never.wait()

    decisions.respond = hang
    loop_errors = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: loop_errors.append(context))
    with quick_check.review_scope(QUESTION, _source()):
        document = DocumentCancellation() if batch_stop else None
        token = current_document.set(document)
        try:
            quick_check.packet_pinned(_context(), PAGE)
        finally:
            current_document.reset(token)
        await asyncio.wait_for(_until(lambda: len(decisions.requests) == 2), timeout=5)
        [task] = list(quick_check._RUNNING)
        if document is None:
            task.cancel()
        else:
            document.stop()
        results = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5)
    await asyncio.sleep(0)
    assert isinstance(results[0], asyncio.CancelledError)
    assert not quick_check._RUNNING
    assert [client.is_closed() for client in decisions.clients] == [True]
    assert captured.events == [] and captured.reports == [] and loop_errors == []
    [line] = [record for record in caplog.records if getattr(record, "event", None) == "review_quick_check"]
    assert line.quick_check == {"packet_id": "packet-1", "wording_id": "v6-shadow", "status": "cancelled"}


async def _until(condition):
    while not condition():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_concurrent_reviews_each_check_their_own_packets(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    both_bound = asyncio.Barrier(2)

    async def review(episode):
        with quick_check.review_scope(QUESTION, _source()):
            await both_bound.wait()
            context = ReviewContext(SCOPE, episode, "reviewer")
            quick_check.packet_pinned(context, PAGE)
            quick_check.packet_pinned(context, PAGE)
            await _drain()

    await asyncio.gather(review("episode-1"), review("episode-2"))
    assert sorted(event["output_summary"]["episode_id"] for event in captured.events) == ["episode-1", "episode-2"]
    assert len(decisions.requests) == 4


@pytest.mark.asyncio
async def test_chat_review_binds_the_scope_only_while_the_reviewer_runs(monkeypatch):
    from src.lib.openai_agents import extraction_trace_events
    from src.lib.validation_review import chat
    from src.lib.validation_review.chat import ChatReview

    review = ChatReview("owner", "document", "session", "turn", None, (), QUESTION)
    record = SimpleNamespace(extraction_result_id="source", metadata={"execution_context": {"source_kind": "chat"}})
    context = SimpleNamespace(episode_id="episode", history_scope=None, actor_id="supervisor")
    monkeypatch.setattr(review, "context", lambda _: context)
    monkeypatch.setattr(review, "saved_review_outcome", lambda _: None)
    monkeypatch.setattr(review, "reference", lambda _: dict(artifact_id="artifact", episode_id="episode",
                                                             plan_ref="plan"))
    # The record's own question, from the turn that extracted it, not this turn's message.
    earlier = "Which transgenic stocks were used?"
    monkeypatch.setattr(review, "review_request", lambda reviewed: earlier if reviewed is record else None)
    adapter = SimpleNamespace(initial=AsyncMock(), advance=AsyncMock(), execute=None, prepare_inputs=None,
                              refresh_inputs=None)
    monkeypatch.setattr(chat, "ValidatorAdapter", lambda *a, **kw: adapter)
    monkeypatch.setattr(review, "extractor_adapter",
                        lambda *a: SimpleNamespace(request=None, check_followup=None, receipt={"agent_key": "saved", "contract": None}))
    monkeypatch.setattr(chat.reviewer, "create_supervisor_phase", lambda *a, **kw: SimpleNamespace(tools=[]))
    monkeypatch.setattr(extraction_trace_events, "write_extraction_trace_event", lambda **kw: None)
    during = []

    async def run(*args, **kwargs):
        during.append(quick_check._SCOPE.get())
        return {"review": {"ready": True}}

    monkeypatch.setattr(chat.reviewer, "run", run)
    assert quick_check._SCOPE.get() is None
    assert await review.review_result(record) == {"review": {"ready": True}}
    [scope] = during
    assert scope.curator_request == earlier and scope.record is record and scope.checked == set()
    assert quick_check._SCOPE.get() is None


@pytest.mark.asyncio
async def test_logged_event_and_line_carry_no_quotes_values_or_request_text(decisions, captured, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=quick_check.__name__)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _packet())
    delegation = "List the transgenic fly stocks used in the paper."
    metadata = {"execution_context": {"source_kind": "flow", "executed_query": delegation}}
    with quick_check.review_scope(QUESTION, _source(metadata)):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    [line] = [record for record in caplog.records if getattr(record, "event", None) == "review_quick_check"]
    assert event["output_summary"]["request_source"] == "delegation"
    assert delegation in decisions.requests[0]["body"]["input"]
    logged = json.dumps(event, default=str) + json.dumps(line.quick_check, default=str)
    packet = _packet()
    quotes = [item["verified_quote"] for item in packet["evidence"].values() if "verified_quote" in item]
    values = [record["values"]["label"] for record in packet["records"]] + [
        record["values"]["source_label"] for record in packet["records"]]
    for text in [QUESTION, delegation, "Exact symbol match.", "FB:FBgn0259685", *quotes, *values]:
        assert text not in logged, text


def _phenotype_packet():
    """The shape of a phenotype review packet (dev trace f235da27): sub-records, and evidence-quote
    records whose values are an evidence handle. Texts are placeholders."""
    quote = {"page": 3, "section": "Figure Legends", "subsection": "Fig. 1", "entity": "Figure 1e",
             "field_paths": ["phenotype_annotation_object"], "verified_quote": "Treated larvae showed fewer sheaths."}
    return {
        "packet_id": "69c38ca9-0000-4000-8000-000000000000",
        "evidence": {
            "E1": quote,
            "E2": {"page": 3, "section": "Figure Legends", "subsection": "Fig. 1", "entity": "Figure 1e",
                   "same_quote_as": "E1"},
            "E3": {"page": 2, "section": "Results", "verified_quote": "Larvae were treated from 3 to 4 dpf."},
        },
        "records": [
            {"record": "R1", "type": "PhenotypeSubject", "role": "validated_reference", "target_id": "t1",
             "review": [{"handle": "D1", "review": "record"}], "values": {"resolution_note": "Pending subject."},
             "definition_notes": [], "definition_state": "in_development"},
            {"record": "R2", "type": "PhenotypeTerm", "role": "validated_reference", "target_id": "t2",
             "review": [{"handle": "D2", "review": "record"}], "evidence": ["E1"],
             "values": {"curie": None, "label": None, "mention": "sheath number"}},
            {"record": "R3", "type": "Reference", "role": "validated_reference", "target_id": "t3",
             "review": [{"handle": "D3", "review": "record"}], "values": {}},
            {"record": "R4", "type": "EvidenceQuote", "role": "metadata_only", "target_id": "t4",
             "review": [{"handle": "D4", "review": "record"}], "values": "E2", "evidence": ["E1"]},
            {"record": "R5", "type": "EvidenceQuote", "role": "metadata_only", "target_id": "t5",
             "review": [{"handle": "D5", "review": "record"}], "values": "E3", "evidence": ["E3"]},
            {"record": "R6", "type": "PhenotypeAnnotation", "role": "curatable_unit", "target_id": "t6",
             "evidence": ["E1", "E3"], "object_refs": ["R1", "R2", "R3"],
             "values": {"negated": False, "rationale": "Panel e shows fewer sheaths."},
             "review": [
                 {"handle": "D6", "review": "validator_answer", "validator": "condition_validator",
                  "field": "condition_relations[0].conditions[0]", "status": "resolved",
                  "values": {"condition_class_curie": "ZECO:0000238"}, "evidence": ["E1"]},
                 {"handle": "D7", "review": "lookup_not_supported", "validator": "subject_validator"},
             ]},
        ],
    }


def test_sub_records_are_rendered_and_numbered_but_never_asked():
    records = quick_check.packet_records(_phenotype_packet())
    assert [(record["record"], record["kind"], record["asked"]) for record in records] == [
        ("R1", "sub_record", False), ("R2", "sub_record", False), ("R3", "sub_record", False),
        ("R4", "sub_record", False), ("R5", "sub_record", False), ("R6", "object", True)]
    assert records[3]["values"] == {"value": "E2"} and records[4]["values"] == {"value": "E3"}
    prepared = quick_check.prepare_check(_phenotype_packet(), request=QUESTION)
    forward, reverse = prepared.calls
    assert forward.input.index("Record R1 (PhenotypeSubject, role validated_reference):") < forward.input.index(
        'Record R4 (EvidenceQuote, role metadata_only):\n  value: "E2"') < forward.input.index(
        "Record R6 (PhenotypeAnnotation, role curatable_unit):")
    assert reverse.input.index("Record R1 (PhenotypeAnnotation, role curatable_unit):") < reverse.input.index(
        "Record R6 (PhenotypeSubject, role validated_reference):")
    assert [question["name"] for question, *_ in forward.asked] == [
        "scope_lenient__R6", "sup_neg__R6", "own_neg__R6", "val_entity__R6V1", "choice3__R6"]
    assert [question["name"] for question, *_ in reverse.asked] == [
        "scope_lenient__R1", "sup_neg__R1", "own_neg__R1", "val_entity__R1V1", "choice3__R1"]
    assert {label for _, label, *_ in forward.asked + reverse.asked} == {"R6"}


def test_a_real_phenotype_group_renders_exactly_as_the_trial_did():
    """Trial group dev_replay:C_doug_min15:77ce5554 (placeholder text), rendered by the trial's run_v2."""
    packet = json.loads((FIXTURES / "quick_check_phenotype_packet.json").read_text())
    golden = json.loads((FIXTURES / "quick_check_phenotype_golden.json").read_text())
    records = quick_check.rendered_records(quick_check.packet_records(packet))
    assert {record["kind"] for record in records} == {"object", "sub_record"}
    for order in (quick_check.FORWARD, quick_check.REVERSED):
        labelled = quick_check.ordered(records, order)
        assert {rid: record["record"] for rid, record in labelled} == golden[order]["labels"]
        assert quick_check.build_input(golden["request"], labelled) == golden[order]["input"]
    prepared = quick_check.prepare_check(packet, request=golden["request"])
    asked = {label for call in prepared.calls for _, label, *_ in call.asked}
    assert asked == {record["record"] for record in records if record["type"] == "PhenotypeAnnotation"}


def test_a_top_level_record_whose_values_are_an_evidence_handle_renders_like_the_trial():
    packet = _phenotype_packet()
    packet["records"][4]["role"] = None
    [record] = [record for record in quick_check.packet_records(packet) if record["record"] == "R5"]
    assert record["asked"] and record["values"] == {"value": "E3"}
    text = quick_check.build_input(QUESTION, quick_check.ordered([record], "forward"))
    assert '  value: "E3"\n  evidence E3 (page 2, Results): "Larvae were treated from 3 to 4 dpf."' in text
    with pytest.raises(TypeError):
        quick_check._record_values(["E3"])


@pytest.mark.asyncio
async def test_a_phenotype_packet_with_evidence_quote_records_is_checked(decisions, captured, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "shadow")
    monkeypatch.setattr(quick_check, "_load_packet", lambda *args: _phenotype_packet())
    with quick_check.review_scope(QUESTION, _source()):
        quick_check.packet_pinned(_context(), PAGE)
        await _drain()
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["status"] == "completed" and captured.reports == []
    assert payload["record_count"] == 6 and payload["asked_record_count"] == 1
    assert [len(request["body"]["questions"]) for request in decisions.requests] == [5, 5]
    rows = {row["record"]: row for row in payload["records"]}
    for label in ("R1", "R2", "R3", "R4", "R5"):
        assert rows[label]["routes"] == {"removal_only": "sol", "balanced": "sol", "strict": "sol"}
        assert set(rows[label]["route_reasons"].values()) == {"sub_record"}
        assert not set(rows[label]) & {"forward", "reversed", "average"}
    assert rows["R6"]["routes"] == {"removal_only": "sol", "balanced": "skip", "strict": "skip"}
    assert rows["R6"]["forward"]["val_entity"] == {"R6V1": 1.0}


@pytest.mark.parametrize("page, section, shown", [
    (2, "Results", 'E1 (page 2, Results): "q"'),
    (None, "Results", 'E1 (Results): "q"'),
    (2, None, 'E1 (page 2): "q"'),
    (None, None, 'E1: "q"'),
])
def test_an_evidence_line_names_only_the_page_and_section_it_has(page, section, shown):
    # ALL-1460: a quote from a file with no page (converted text) is never shown as "page None".
    record = {"type": "Gene", "role": None, "values": {},
              "evidence": [{"id": "E1", "page": page, "section": section, "quote": "q"}], "validators": []}

    line = quick_check._record_block("R1", record, quick_check.DEFINITION).splitlines()[1]

    assert line == f"  evidence {shown}"
    assert "None" not in line


def _strict_skip_packet(validators=False):
    packet = _packet(validators=validators)
    handles = {}
    for record in packet["records"]:
        for entry in record.get("review") or []:
            if "handle" in entry:
                handles[entry["handle"]] = {
                    "record": record["record"],
                    "target_id": record.get("target_id"),
                    "decision_unit_id": record.get("target_id"),
                    "expected_version": 0,
                    "extraction_ref": "baseline-sha",
                }
    packet["handles"] = handles
    packet["ready"] = False
    return packet


@pytest.mark.parametrize(
    "item,expected_reason",
    [
        ({"record": None, "review": [{"review": "record", "handle": "D1"}]}, "not_top_level"),
        ({"record": "R1", "source_unavailable": "conflict", "review": [{"review": "record", "handle": "D1"}]},
         "source_unavailable"),
        ({"record": "R1", "role": "supporting_reference", "review": [{"review": "record", "handle": "D1"}]},
         "sub_record"),
        ({"record": "R1", "role": "curatable_unit", "review": []}, "no_review_items"),
        ({"record": "R1", "role": "curatable_unit", "review": [{"review": "waiting", "codes": ["execution_pending"]}]},
         "waiting"),
        ({"record": "R1", "role": "curatable_unit", "review": [{"review": "uncertain_outcome", "handle": "D1"}]},
         "uncertain_outcome"),
        ({"record": "R1", "role": "curatable_unit", "review": [{"review": "optional_input_absent", "handle": "D1"}]},
         "optional_input_absent"),
        ({"record": "R1", "role": "curatable_unit", "review": [{"review": "lookup_not_supported", "handle": "D1"}]},
         "lookup_not_supported"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "validator_answer", "status": "resolved", "handles": {"a": "D1", "b": "D2"}}]},
         "multi_component_handles"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "record", "handle": "D1", "earlier_decision": "accept"}]},
         "earlier_decision"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "record", "handle": "D1", "earlier_decisions": {"a": "accept"}}]},
         "earlier_decision"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "validator_answer", "handle": "D1", "status": "resolved", "outcome": "failed"}]},
         "incomplete_validator_outcome"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "validator_answer", "handle": "D1", "status": "failed"}]},
         "unanswered_validator"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "validator_answer", "handle": "D1", "status": None}]},
         "unanswered_validator"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "validator_answer", "handle": "D1", "status": "not_validated"}]},
         "unanswered_validator"),
        ({"record": "R1", "role": "curatable_unit",
          "review": [{"review": "validator_answer", "handle": "D1", "status": "no_completion"}]},
         "unanswered_validator"),
    ],
)
def test_strict_skip_structural_guards_block_ineligible_records(item, expected_reason):
    handles, reason = quick_check._strict_skip_handles(item, {"D1": {}, "D2": {}})
    assert handles == [] and reason == expected_reason


def test_strict_skip_structural_guards_block_prior_version_and_duplicate_decision_unit():
    prior_item = {"record": "R1", "role": "curatable_unit", "review": [{"review": "record", "handle": "D1"}]}
    handles, reason = quick_check._strict_skip_handles(
        prior_item, {"D1": {"decision_unit_id": "u1", "expected_version": 1}}
    )
    assert handles == [] and reason == "prior_decision_version"

    dup_item = {
        "record": "R1",
        "role": "curatable_unit",
        "review": [
            {"review": "validator_answer", "handle": "D1", "status": "resolved"},
            {"review": "validator_answer", "handle": "D2", "status": "resolved"},
        ],
    }
    handles, reason = quick_check._strict_skip_handles(
        dup_item,
        {
            "D1": {"decision_unit_id": "u1", "expected_version": 0},
            "D2": {"decision_unit_id": "u1", "expected_version": 0},
        },
    )
    assert handles == [] and reason == "duplicate_decision_unit"


def test_strict_skip_structural_guards_allow_clean_record_and_completed_validators():
    item = {
        "record": "R1",
        "role": "curatable_unit",
        "review": [
            {"review": "record", "handle": "D1"},
            {"review": "validator_answer", "handle": "D2", "status": "resolved"},
        ],
    }
    handles, reason = quick_check._strict_skip_handles(
        item,
        {
            "D1": {"decision_unit_id": "u1", "expected_version": 0},
            "D2": {"decision_unit_id": "u2", "expected_version": 0},
        },
    )
    assert handles == ["D1", "D2"] and reason is None


@pytest.mark.asyncio
async def test_strict_skip_auto_accepts_all_eligible_records_and_skips_reviewer(
    decisions, captured, monkeypatch, caplog
):
    from src.lib.validation_review import admission, decisions as review_decisions, reads

    caplog.set_level(logging.INFO, logger=quick_check.__name__)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))
    recorded = []

    def fake_record(context, *, checkpoint_request, operation_id, packet_id, packet_decisions):
        recorded.append((context, checkpoint_request, operation_id, packet_id, packet_decisions))
        return {"decision_id": "dec-strict-1", "ready": True, "applied": []}

    monkeypatch.setattr(review_decisions, "record_packet_decisions", fake_record)
    ready_status = {"episode_id": "episode-1", "state": "complete", "ready": True}
    monkeypatch.setattr(admission, "status", lambda *a: ready_status)
    advance = AsyncMock()
    checkpoint = Mock(return_value="checkpoint-req")

    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=checkpoint,
        advance_work=advance,
    )

    assert outcome == {"output": None, "review": ready_status}
    advance.assert_awaited_once()
    checkpoint.assert_called_once()
    assert len(recorded) == 1
    actor_ctx, ckpt_req, op_id, pkt_id, pkt_decisions = recorded[0]
    assert actor_ctx.actor_id == "validation_review.quick_check:gpt-6-luna"
    assert actor_ctx.actor_type == "agent"
    assert ckpt_req == "checkpoint-req"
    assert op_id == "quick-check-strict-skip:packet-1"
    assert pkt_id == "packet-1"
    assert pkt_decisions == [
        {"handle": f"D{i}", "action": "accept", "reason": None, "absence_assessment": None, "unresolved_fields": None}
        for i in range(1, 7)
    ]
    [event] = captured.events
    assert event["event_type"] == "review_quick_check.strict_skip"
    payload = event["output_summary"]
    assert payload["provider"] == "openai"
    assert payload["model"] == "gpt-6-luna"
    assert payload["mode"] == "strict_skip"
    assert payload["status"] == "completed"
    assert payload["auto_accepted_record_count"] == 6
    assert payload["auto_accepted_handle_count"] == 6
    assert payload["skipped_reviewer"] is True
    assert payload["decision_id"] == "dec-strict-1"
    assert all(row["applied_route"] == "skip" for row in payload["records"])
    assert captured.reports == []
    [line] = [rec for rec in caplog.records if getattr(rec, "event", None) == "review_quick_check"]
    logged = json.dumps(event, default=str) + json.dumps(line.quick_check, default=str)
    for secret in [QUESTION, *[item["verified_quote"] for item in packet["evidence"].values() if "verified_quote" in item]]:
        assert secret not in logged


@pytest.mark.asyncio
async def test_strict_skip_never_auto_removes_and_respects_structural_blocks(decisions, captured, monkeypatch):
    from src.lib.validation_review import admission, decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    # R4 has an optional_input_absent entry -> blocked even when Luna says skip.
    packet["records"][3]["review"].append({"review": "optional_input_absent", "handle": "D9"})
    packet["handles"]["D9"] = {"record": "R4", "target_id": "t4", "decision_unit_id": "t4", "expected_version": 0}
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))

    # R1: skip; R2: remove (must NOT auto-remove -> stays for sol); R3: sol; R4: skip (blocked); R5, R6: skip.
    def custom_answers(body):
        is_forward = body["prompt_cache_key"].endswith(":forward")
        # Forward labels R1..R6 map to R1..R6; reversed labels R1..R6 map to R6..R1.
        r2_label = "R2" if is_forward else "R5"
        r3_label = "R3" if is_forward else "R4"
        overrides = {
            f"scope_lenient__{r2_label}": 0.05,
            f"choice3__{r2_label}": 0.05,
            f"scope_lenient__{r3_label}": 0.6,
            f"choice3__{r3_label}": 0.4,
        }
        return {"answers": _answers(body["questions"], overrides=overrides),
                "usage": {"input_tokens": 1000, "output_tokens": 0}}

    decisions.respond = custom_answers
    recorded = []
    monkeypatch.setattr(review_decisions, "record_packet_decisions",
                        lambda *a, **kw: recorded.append(kw["packet_decisions"]) or {"decision_id": "dec-part"})
    monkeypatch.setattr(admission, "status", lambda *a: {"episode_id": "episode-1", "state": "pending", "ready": False})
    advance = AsyncMock()

    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(return_value="ckpt"),
        advance_work=advance,
    )

    assert outcome is None
    advance.assert_awaited_once()
    assert [item["handle"] for item in recorded[0]] == ["D1", "D5", "D6"]
    assert all(item["action"] == "accept" and item["reason"] is None for item in recorded[0])
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["auto_accepted_record_count"] == 3
    assert payload["auto_accepted_handle_count"] == 3
    assert payload["skipped_reviewer"] is False
    assert payload["decision_id"] == "dec-part"
    rows = {row["record"]: row for row in payload["records"]}
    assert rows["R1"]["applied_route"] == "skip"
    assert rows["R2"]["routes"]["strict"] == "remove" and rows["R2"]["applied_route"] == "sol"
    assert rows["R3"]["routes"]["strict"] == "sol" and rows["R3"]["applied_route"] == "sol"
    assert rows["R4"]["routes"]["strict"] == "skip" and rows["R4"]["applied_route"] == "sol"
    assert rows["R4"]["skip_blocked_reason"] == "optional_input_absent"
    assert rows["R5"]["applied_route"] == "skip" and rows["R6"]["applied_route"] == "skip"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["provider_error", "commit_error", "missing_credentials"])
async def test_strict_skip_fails_open_on_operational_errors(failure_mode, decisions, captured, monkeypatch):
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))
    if failure_mode == "provider_error":
        decisions.respond = lambda body: httpx2.Response(503, json={"error": {"message": "down"}})
    elif failure_mode == "commit_error":
        monkeypatch.setattr(review_decisions, "record_packet_decisions", Mock(side_effect=RuntimeError("db conflict")))
    else:
        monkeypatch.setattr(quick_check, "_decisions_client", Mock(side_effect=quick_check.QuickCheckUnavailable("no key")))

    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(return_value="ckpt"),
        advance_work=AsyncMock(),
    )

    assert outcome is None
    [event] = captured.events
    assert event["event_type"] == "review_quick_check.strict_skip"
    payload = event["output_summary"]
    assert payload["status"] == "failed"
    assert payload["skipped_reviewer"] is False
    assert payload["decision_id"] is None
    if "records" in payload:
        assert all(row["applied_route"] == "sol" for row in payload["records"])
    assert len(captured.reports) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_factory", [
    lambda: asyncio.CancelledError(),
    lambda: __import__(
        "src.lib.openai_agents.paper_run_budget", fromlist=["PaperRunBudgetExceededError"]
    ).PaperRunBudgetExceededError(limit_type="wall_clock", limit=60.0, observed=61.0, run_kind="flow"),
])
async def test_strict_skip_propagates_cancellation_and_paper_run_budget_without_sentry_report(
    exc_factory, captured, monkeypatch
):
    from src.lib.validation_review import reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))

    class _FailingClient:
        provider = "openai"
        model = "gpt-6-luna"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def ask(self, *args, **kwargs):
            raise exc_factory()

    monkeypatch.setattr(quick_check, "_decisions_client", lambda provider=None: _FailingClient())

    with pytest.raises(type(exc_factory())):
        await quick_check.apply_strict_skip(
            _context(),
            curator_request=QUESTION,
            record=_source(),
            checkpoint_provider=Mock(),
            advance_work=AsyncMock(),
        )
    assert captured.reports == [] and captured.events == []


@pytest.mark.asyncio
async def test_strict_skip_noops_when_pin_returns_none_or_mode_not_strict_skip(decisions, captured, monkeypatch):
    from src.lib.validation_review import reads

    pin = Mock(return_value=None)
    monkeypatch.setattr(reads, "pin_review_packet", pin)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "off")
    assert await quick_check.apply_strict_skip(
        _context(), curator_request=QUESTION, record=_source(), checkpoint_provider=Mock(), advance_work=AsyncMock()
    ) is None
    pin.assert_not_called()

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    assert await quick_check.apply_strict_skip(
        _context(), curator_request=QUESTION, record=_source(), checkpoint_provider=Mock(), advance_work=AsyncMock()
    ) is None
    pin.assert_called_once()
    assert decisions.requests == [] and captured.events == []


@pytest.mark.asyncio
async def test_chat_review_skips_reviewer_phase_when_strict_skip_completes_episode(monkeypatch):
    from src.lib.validation_review import chat
    from src.lib.validation_review.chat import ChatReview

    review = ChatReview("owner", "document", "session", "turn", None, (), QUESTION)
    record = SimpleNamespace(extraction_result_id="source", metadata={"execution_context": {"source_kind": "chat"}})
    context = SimpleNamespace(episode_id="episode", history_scope=SCOPE, actor_id="supervisor")
    monkeypatch.setattr(review, "context", lambda _: context)
    monkeypatch.setattr(review, "saved_review_outcome", lambda _: None)
    monkeypatch.setattr(review, "reference", lambda _: dict(artifact_id="artifact", episode_id="episode", plan_ref="plan"))
    monkeypatch.setattr(review, "review_request", lambda _: QUESTION)
    adapter = SimpleNamespace(initial=AsyncMock(), advance=AsyncMock())
    monkeypatch.setattr(chat, "ValidatorAdapter", lambda *a, **kw: adapter)
    monkeypatch.setattr(review, "extractor_adapter",
                        lambda *a: SimpleNamespace(request=None, check_followup=None, receipt={"agent_key": "saved", "contract": None}))
    create_phase = Mock(side_effect=AssertionError("reviewer phase must not be created when strict_skip completes review"))
    run_reviewer = AsyncMock(side_effect=AssertionError("reviewer must not run when strict_skip completes review"))
    monkeypatch.setattr(chat.reviewer, "create_supervisor_phase", create_phase)
    monkeypatch.setattr(chat.reviewer, "run", run_reviewer)
    expected = {"output": None, "review": {"episode_id": "episode", "state": "complete", "ready": True}}
    monkeypatch.setattr(quick_check, "apply_strict_skip", AsyncMock(return_value=expected))

    assert await review.review_result(record) == expected
    create_phase.assert_not_called()
    run_reviewer.assert_not_awaited()


@pytest.mark.asyncio
async def test_strict_skip_does_not_swallow_post_commit_advance_work_error(decisions, captured, monkeypatch):
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))
    monkeypatch.setattr(
        review_decisions,
        "record_packet_decisions",
        lambda *a, **kw: {"decision_id": "dec-committed", "ready": False, "applied": []},
    )
    advance = AsyncMock(side_effect=TimeoutError("wave-2 deadline"))

    with pytest.raises(TimeoutError, match="wave-2 deadline"):
        await quick_check.apply_strict_skip(
            _context(),
            curator_request=QUESTION,
            record=_source(),
            checkpoint_provider=Mock(return_value="ckpt"),
            advance_work=advance,
        )

    assert captured.reports == []
    [event] = captured.events
    assert event["event_type"] == "review_quick_check.strict_skip"
    assert event["output_summary"]["decision_id"] == "dec-committed"
    assert event["output_summary"]["skipped_reviewer"] is False


@pytest.mark.asyncio
async def test_strict_skip_is_bypassed_when_benchmark_route_plan_is_active(decisions, captured, monkeypatch):
    from src.lib.validation_review import reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setattr("src.lib.openai_agents.benchmark_routing.benchmark_route_plan_active", lambda: True)
    pin = Mock(side_effect=AssertionError("pin_review_packet must not run during benchmark route"))
    monkeypatch.setattr(reads, "pin_review_packet", pin)

    assert await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(),
        advance_work=AsyncMock(),
    ) is None
    pin.assert_not_called()
    assert decisions.requests == [] and captured.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", [2.0, True, -0.1, float("nan"), float("inf")])
@pytest.mark.parametrize("kind", ["predicate", "choice"])
async def test_strict_skip_rejects_invalid_or_out_of_range_provider_probabilities(
    bad_value, kind, captured, monkeypatch
):
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))
    record_spy = Mock(side_effect=AssertionError("must not auto-accept with invalid probabilities"))
    monkeypatch.setattr(review_decisions, "record_packet_decisions", record_spy)

    class _BadProbClient:
        provider = "openai"
        model = "gpt-6-luna"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def ask(self, *, input_text, questions, cache_key=None):
            answers = _answers(questions)
            for answer in answers:
                if kind == "predicate" and answer["type"] == "predicate" and answer["name"].startswith("scope_lenient__"):
                    answer["probability"] = bad_value
                    break
                if kind == "choice" and answer["type"] == "choice":
                    answer["probabilities"][0]["probability"] = bad_value
                    break
            return DecisionsCallResult(
                answers=answers,
                usage={"input": 500, "cached_input": 0, "cache_write_input": 0, "output": 0},
                request_id=None,
            )

    monkeypatch.setattr(quick_check, "_decisions_client", lambda provider=None: _BadProbClient())

    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(),
        advance_work=AsyncMock(),
    )

    assert outcome is None
    record_spy.assert_not_called()
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["status"] == "failed"
    assert payload["error"] == {"type": "QuickCheckResponseError"}
    assert payload["routes"]["strict"]["skip"] == 0
    assert all(row["applied_route"] == "sol" for row in payload["records"])
    assert len(captured.reports) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("dup_kind", ["question_name", "choice_value"])
async def test_strict_skip_rejects_duplicate_question_names_and_choice_values(
    dup_kind, captured, monkeypatch
):
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("packet-1", copy.deepcopy(packet), None))
    record_spy = Mock(side_effect=AssertionError("must not auto-accept with duplicate entries"))
    monkeypatch.setattr(review_decisions, "record_packet_decisions", record_spy)

    class _DupClient:
        provider = "openai"
        model = "gpt-6-luna"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def ask(self, *, input_text, questions, cache_key=None):
            answers = _answers(questions)
            if dup_kind == "question_name":
                # A refusal followed by a favorable answer for the same question name must fail.
                target_name = next(a["name"] for a in answers if a["name"].startswith("scope_lenient__"))
                answers.insert(0, {"type": "refusal", "name": target_name})
            else:
                # Duplicate "accept" probability entry within one choice answer must fail.
                choice_answer = next(a for a in answers if a["type"] == "choice")
                choice_answer["probabilities"].insert(0, {"value": "accept", "probability": 0.05})
            return DecisionsCallResult(
                answers=answers,
                usage={"input": 500, "cached_input": 0, "cache_write_input": 0, "output": 0},
                request_id=None,
            )

    monkeypatch.setattr(quick_check, "_decisions_client", lambda provider=None: _DupClient())

    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(),
        advance_work=AsyncMock(),
    )

    assert outcome is None
    record_spy.assert_not_called()
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["status"] == "failed"
    assert payload["error"] == {"type": "QuickCheckResponseError"}
    assert payload["routes"]["strict"]["skip"] == 0
    assert len(captured.reports) == 1


@pytest.mark.asyncio
async def test_strict_skip_propagates_episode_deadline_expiry_as_review_stopped(captured, monkeypatch):
    from datetime import timedelta
    from src.lib.validation_review import admission, reads
    from src.lib.validation_review.admission import ReviewStopped

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    # 0.02s remaining episode deadline.
    monkeypatch.setattr(
        reads,
        "pin_review_packet",
        lambda *a, **kw: ("packet-1", copy.deepcopy(packet), admission.now() + timedelta(seconds=0.02)),
    )

    class _SlowClient:
        provider = "openai"
        model = "gpt-6-luna"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def ask(self, *args, **kwargs):
            await asyncio.sleep(5)

    monkeypatch.setattr(quick_check, "_decisions_client", lambda provider=None: _SlowClient())

    with pytest.raises(ReviewStopped, match="expired"):
        await quick_check.apply_strict_skip(
            _context(),
            curator_request=QUESTION,
            record=_source(),
            checkpoint_provider=Mock(),
            advance_work=AsyncMock(),
        )

    assert captured.reports == []
    assert captured.events == []


@pytest.mark.asyncio
async def test_strict_skip_expired_before_dispatch_makes_zero_provider_calls(captured, monkeypatch):
    from datetime import timedelta
    from src.lib.validation_review import admission, reads
    from src.lib.validation_review.admission import ReviewStopped

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    packet = _strict_skip_packet(validators=False)
    # Episode deadline already elapsed before dispatch (e.g., slow packet preparation).
    monkeypatch.setattr(
        reads,
        "pin_review_packet",
        lambda *a, **kw: ("packet-1", copy.deepcopy(packet), admission.now() - timedelta(seconds=2)),
    )

    post_calls = []

    class _NoCallClient:
        provider = "openai"
        model = "gpt-6-luna"

        async def __aenter__(self):
            post_calls.append("enter")
            return self

        async def __aexit__(self, *args):
            return False

        async def ask(self, *args, **kwargs):
            post_calls.append("post")
            raise AssertionError("Luna provider must not be called after episode expiry")

    monkeypatch.setattr(quick_check, "_decisions_client", lambda provider=None: _NoCallClient())

    with pytest.raises(ReviewStopped, match="expired"):
        await quick_check.apply_strict_skip(
            _context(),
            curator_request=QUESTION,
            record=_source(),
            checkpoint_provider=Mock(),
            advance_work=AsyncMock(),
        )

    assert post_calls == []
    assert captured.reports == []
    assert captured.events == []


def _grouped_phenotype_packet(
    group_count: int,
    *,
    sub_records_per_group: int = 4,
    quote_chars: int = 900,
    trailing_sub_records: int = 0,
):
    """Build a realistic phenotype-like packet: sub-records directly preceding each top-level object."""
    records = []
    evidence = {}
    handles = {}
    rec_idx = 0
    for g in range(1, group_count + 1):
        eh = f"E{g}"
        evidence[eh] = {
            "page": (g % 12) + 1,
            "section": "Results",
            "verified_quote": f"Group {g} experimental evidence: " + ("q" * quote_chars),
        }
        sub_labels = []
        for s in range(1, sub_records_per_group + 1):
            rec_idx += 1
            rlabel = f"R{rec_idx}"
            sub_labels.append(rlabel)
            dhandle = f"D{rec_idx}"
            handles[dhandle] = {
                "record": rlabel,
                "target_id": f"t-{rec_idx}",
                "decision_unit_id": f"u-{rec_idx}",
                "expected_version": 0,
            }
            records.append({
                "record": rlabel,
                "type": "PhenotypeTerm" if s == 1 else "EvidenceQuote",
                "role": "validated_reference" if s == 1 else "metadata_only",
                "target_id": f"t-{rec_idx}",
                "evidence": [eh],
                "values": {"mention": f"group-{g}-sub-{s}", "detail": "x" * 200},
                "review": [{"handle": dhandle, "review": "record"}],
            })
        rec_idx += 1
        obj_label = f"R{rec_idx}"
        dhandle = f"D{rec_idx}"
        vhandle = f"V{rec_idx}"
        handles[dhandle] = {
            "record": obj_label,
            "target_id": f"t-{rec_idx}",
            "decision_unit_id": f"u-{rec_idx}",
            "expected_version": 0,
        }
        handles[vhandle] = {
            "record": obj_label,
            "target_id": f"t-{rec_idx}",
            "decision_unit_id": f"uv-{rec_idx}",
            "expected_version": 0,
        }
        records.append({
            "record": obj_label,
            "type": "PhenotypeAnnotation",
            "role": "curatable_unit",
            "target_id": f"t-{rec_idx}",
            "evidence": [eh],
            "object_refs": sub_labels,
            "values": {"label": f"group-{g}-annotation", "rationale": "r" * 200},
            "review": [
                {"handle": dhandle, "review": "record"},
                {
                    "handle": vhandle,
                    "review": "validator_answer",
                    "validator": "condition_validator",
                    "field": "condition",
                    "status": "resolved",
                    "values": {"curie": f"ZECO:{g:07d}"},
                    "explanation": "Matched ontology term.",
                },
            ],
        })
    for t in range(1, trailing_sub_records + 1):
        rec_idx += 1
        rlabel = f"R{rec_idx}"
        records.append({
            "record": rlabel,
            "type": "EvidenceQuote",
            "role": "metadata_only",
            "target_id": f"t-{rec_idx}",
            "evidence": ["E1"],
            "values": {"mention": f"trailing-sub-{t}"},
            "review": [{"handle": f"D{rec_idx}", "review": "record"}],
        })
    return {"packet_id": "packet-grouped", "evidence": evidence, "records": records, "handles": handles}


@pytest.mark.asyncio
async def test_single_batch_exact_parity_when_packet_fits_under_max_request_chars(decisions):
    golden = _golden()
    packet = _packet()
    prepared = quick_check.prepare_check(packet, request=QUESTION)
    assert len(prepared.calls) == 2
    assert all(call.batch_index is None for call in prepared.calls)
    for call in prepared.calls:
        assert call.input == golden[call.order]["input"]
        assert [q for q, *_ in call.asked] == golden[call.order]["questions"]

    async with decisions.client() as client:
        outcomes = await quick_check.run_check(prepared, client, cache_key="pkt-single")
    result = quick_check.summarize(prepared, outcomes)

    assert [req["body"]["prompt_cache_key"] for req in decisions.requests] == [
        "pkt-single:forward",
        "pkt-single:reversed",
    ]
    assert [call["order"] for call in result["calls"]] == ["forward", "reversed"]
    assert all(len(call["requests"]) == 1 for call in result["calls"])
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_multi_batch_contiguous_groups_preserve_sub_records_and_merge_semantics(decisions, monkeypatch):
    # 6 groups × (2 sub-records + 1 asked object) + 2 trailing sub-records = 20 records.
    packet = _grouped_phenotype_packet(6, sub_records_per_group=2, quote_chars=700, trailing_sub_records=2)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "15000")

    prepared = quick_check.prepare_check(packet, request=QUESTION)
    forward_calls = [call for call in prepared.calls if call.order == "forward"]
    reversed_calls = [call for call in prepared.calls if call.order == "reversed"]
    assert len(forward_calls) >= 2 and len(forward_calls) == len(reversed_calls)
    assert [call.batch_index for call in forward_calls] == list(range(len(forward_calls)))

    # Every call stays within both max_request_chars and MAX_QUESTIONS_PER_REQUEST.
    for call in prepared.calls:
        q_chars = len(json.dumps([q for q, *_ in call.asked], ensure_ascii=False))
        assert len(call.input) + q_chars <= 15000
        assert len(call.asked) <= quick_check.MAX_QUESTIONS_PER_REQUEST

    # Verify sub-records stay attached to their top-level group in every forward batch,
    # and trailing unasked sub-records attach to the final batch rather than being dropped.
    seen_groups = []
    for call in forward_calls:
        batch_group_ids = [
            g for g in range(1, 7) if f'"group-{g}-annotation"' in call.input
        ]
        assert batch_group_ids, "every batch must contain at least one asked top-level record"
        for g in batch_group_ids:
            assert f'"group-{g}-sub-1"' in call.input
            assert f'"group-{g}-sub-2"' in call.input
        seen_groups.extend(batch_group_ids)
    assert seen_groups == [1, 2, 3, 4, 5, 6]
    assert '"trailing-sub-1"' in forward_calls[-1].input
    assert '"trailing-sub-2"' in forward_calls[-1].input

    # Track peak in-flight concurrency (must stay <= 2: forward + reversed of one batch at a time)
    # and give distinct scores to group 2 (remove) and group 5 (sol) to verify canonical merging.
    in_flight = 0
    peak_in_flight = 0

    async def respond(body):
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            overrides = {}
            # Find batch-local rid for group-2 and group-5 in this call's input text.
            for block in body["input"].split("\n\nRecord "):
                if '"group-2-annotation"' in block:
                    rid = block.split(" ", 1)[0].removeprefix("Record ")
                    overrides[f"scope_lenient__{rid}"] = 0.05
                    overrides[f"choice3__{rid}"] = 0.05
                elif '"group-5-annotation"' in block:
                    rid = block.split(" ", 1)[0].removeprefix("Record ")
                    overrides[f"own_neg__{rid}"] = 0.5
            return {
                "answers": _answers(body["questions"], overrides=overrides),
                "usage": {"input_tokens": 2000, "output_tokens": 0},
            }
        finally:
            in_flight -= 1

    decisions.respond = respond
    async with decisions.client() as client:
        outcomes = await quick_check.run_check(prepared, client, cache_key="pkt-multi")
    result = quick_check.summarize(prepared, outcomes)

    assert peak_in_flight == 2
    assert result["status"] == "completed"
    assert [call["order"] for call in result["calls"]] == ["forward", "reversed"]
    assert all(len(call["requests"]) == len(forward_calls) for call in result["calls"])
    assert result["usage"]["input"] == 2000 * 2 * len(forward_calls)
    for order in ("forward", "reversed"):
        sent = decisions.order(order)
        assert [item["body"]["prompt_cache_key"] for item in sent] == [
            f"pkt-multi:b{idx}:{order}" for idx in range(len(forward_calls))
        ]

    # Top-level objects are R3, R6, R9, R12, R15, R18 (group 2 = R6, group 5 = R15).
    rows = {row["record"]: row for row in result["records"]}
    assert rows["R3"]["routes"]["strict"] == "skip"
    assert rows["R6"]["routes"]["strict"] == "remove"
    assert rows["R9"]["routes"]["strict"] == "skip"
    assert rows["R12"]["routes"]["strict"] == "skip"
    assert rows["R15"]["routes"]["strict"] == "sol"
    assert rows["R15"]["average"]["own_neg"] == pytest.approx(0.5)
    assert rows["R18"]["routes"]["strict"] == "skip"
    # Sub-records and trailing sub-records stay with supervisor.
    assert rows["R1"]["route_reasons"]["strict"] == "sub_record"
    assert rows["R20"]["route_reasons"]["strict"] == "sub_record"
    assert result["routes"]["strict"] == {"skip": 4, "remove": 1, "sol": 15}


@pytest.mark.asyncio
async def test_large_phenotype_packet_550_records_batches_under_default_350k_cap(decisions, monkeypatch):
    # Regression for KANBAN-2348 / ALL-1967: 110 top-level objects + 440 sub-records = 550 records
    # (>650k rendered input chars) must split into multiple batches well under 350,000 chars each.
    monkeypatch.delenv("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", raising=False)
    packet = _grouped_phenotype_packet(110, sub_records_per_group=4, quote_chars=900)
    assert len(packet["records"]) == 550

    prepared = quick_check.prepare_check(packet, request=QUESTION)
    forward_calls = [call for call in prepared.calls if call.order == "forward"]
    reversed_calls = [call for call in prepared.calls if call.order == "reversed"]
    assert len(forward_calls) >= 3
    assert len(forward_calls) == len(reversed_calls)
    total_input_chars = sum(len(call.input) for call in forward_calls)
    assert total_input_chars > 650_000

    for call in prepared.calls:
        q_chars = len(json.dumps([q for q, *_ in call.asked], ensure_ascii=False))
        assert len(call.input) + q_chars <= 350_000
        assert len(call.asked) <= quick_check.MAX_QUESTIONS_PER_REQUEST

    # Every top-level record (110 total) is asked once per order, zero omissions or duplicates.
    for order_calls in (forward_calls, reversed_calls):
        asked_records = []
        for call in order_calls:
            asked_records.extend({label for _, label, *_ in call.asked})
        assert len(asked_records) == len(set(asked_records)) == 110

    async with decisions.client() as client:
        outcomes = await quick_check.run_check(prepared, client, cache_key="pkt-550")
    result = quick_check.summarize(prepared, outcomes)

    assert result["status"] == "completed"
    assert result["record_count"] == 550
    assert result["asked_record_count"] == 110
    assert [call["order"] for call in result["calls"]] == ["forward", "reversed"]
    assert result["routes"]["strict"] == {"skip": 110, "remove": 0, "sol": 440}
    assert result["usage"]["input"] == 3000 * 2 * len(forward_calls)


@pytest.mark.asyncio
async def test_multi_batch_partial_failure_fails_open_stops_later_batches_and_preserves_usage(
    decisions, captured, monkeypatch
):
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "12000")
    # Build enough groups to guarantee >= 3 batches at 12,000 chars.
    packet = _grouped_phenotype_packet(9, sub_records_per_group=2, quote_chars=700)
    prepared_preview = quick_check.prepare_check(packet, request=QUESTION)
    assert len([call for call in prepared_preview.calls if call.order == "forward"]) >= 3

    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("pkt-partial-fail", copy.deepcopy(packet), None))
    record_spy = Mock(side_effect=AssertionError("must never auto-accept on partial batch failure"))
    monkeypatch.setattr(review_decisions, "record_packet_decisions", record_spy)

    def fail_on_batch_1_reversed(body):
        key = body["prompt_cache_key"]
        if key == "pkt-partial-fail:b1:reversed":
            return httpx2.Response(503, json={"error": {"message": "temporary outage", "code": "server_overloaded"}})
        answers = _answers(body["questions"])
        if key == "pkt-partial-fail:b0:reversed":
            # Include one refusal and omit one answer in batch 0 reversed so we verify
            # partial-failure summaries retain earlier batches' answers and diagnostics.
            answers[0] = {"name": answers[0]["name"], "type": "refusal"}
            answers = answers[:-1]
        return {
            "answers": answers,
            "usage": {"input_tokens": 1500, "output_tokens": 0},
        }

    decisions.respond = fail_on_batch_1_reversed
    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(return_value="ckpt"),
        advance_work=AsyncMock(),
    )

    assert outcome is None
    record_spy.assert_not_called()
    # Batch 0 (2 requests) + Batch 1 (2 requests) ran; Batch 2+ must NOT be dispatched after Batch 1 failed.
    sent_keys = sorted(item["body"]["prompt_cache_key"] for item in decisions.requests)
    assert sent_keys == [
        "pkt-partial-fail:b0:forward",
        "pkt-partial-fail:b0:reversed",
        "pkt-partial-fail:b1:forward",
        "pkt-partial-fail:b1:reversed",
    ]
    [event] = captured.events
    payload = event["output_summary"]
    assert payload["status"] == "failed"
    assert payload["error"] == {"type": "InternalServerError", "status_code": 503, "code": "server_overloaded"}
    assert payload["auto_accepted_record_count"] == 0
    assert payload["skipped_reviewer"] is False
    assert all(row["applied_route"] == "sol" for row in payload["records"])
    assert all("average" not in row for row in payload["records"])
    # 3 completed requests (b0:forward, b0:reversed, b1:forward) × 1500 tokens = 4500 preserved!
    assert payload["usage"]["input"] == 4500
    forward_call, reversed_call = payload["calls"]
    dispatched_b0_b1_questions = sum(
        len(call.asked)
        for call in prepared_preview.calls
        if call.order == "forward" and call.batch_index in {0, 1}
    )
    assert dispatched_b0_b1_questions < sum(
        len(call.asked) for call in prepared_preview.calls if call.order == "forward"
    )
    assert "error" not in forward_call and forward_call["usage"]["input"] == 3000
    assert forward_call["questions"] == dispatched_b0_b1_questions
    assert reversed_call["error"] == payload["error"] and reversed_call["usage"]["input"] == 1500
    assert reversed_call["questions"] == dispatched_b0_b1_questions
    # Batch 0 reversed answers, refusal, and missing-question diagnostics are retained.
    b0_asked_labels = {
        label
        for call in prepared_preview.calls
        if call.order == "reversed" and call.batch_index == 0
        for _, label, *_ in call.asked
    }
    rows_by_label = {row["record"]: row for row in payload["records"]}
    for label in b0_asked_labels:
        assert "reversed" in rows_by_label[label] and rows_by_label[label]["reversed"]
    assert any(item["order"] == "reversed" for item in payload["refused"])
    assert any(item["order"] == "reversed" for item in payload["missing"])
    assert len(captured.reports) == 1


@pytest.mark.asyncio
async def test_oversized_indivisible_record_group_fails_open_without_provider_calls(
    decisions, captured, monkeypatch
):
    from src.lib.validation_review import decisions as review_decisions, reads

    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "strict_skip")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "10000")
    record_spy = Mock(side_effect=AssertionError("must never auto-accept oversized group"))
    monkeypatch.setattr(review_decisions, "record_packet_decisions", record_spy)

    # 1) Standalone oversized indivisible group raises before dispatch and fails open with 0 calls.
    solo_packet = _grouped_phenotype_packet(1, sub_records_per_group=8, quote_chars=1500)
    with pytest.raises(quick_check.QuickCheckBatchTooLargeError) as solo_exc:
        quick_check.prepare_check(solo_packet, request=QUESTION)
    assert solo_exc.value.code == "request_too_large"
    assert solo_exc.value.input_chars > 10000
    assert solo_exc.value.question_count > 0

    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("pkt-solo-huge", copy.deepcopy(solo_packet), None))
    outcome = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(return_value="ckpt"),
        advance_work=AsyncMock(),
    )
    assert outcome is None
    assert decisions.requests == []
    record_spy.assert_not_called()
    assert captured.events[-1]["output_summary"]["status"] == "failed"
    assert captured.events[-1]["output_summary"]["error"]["type"] == "QuickCheckBatchTooLargeError"
    assert captured.events[-1]["output_summary"]["error"]["code"] == "request_too_large"
    assert captured.events[-1]["output_summary"]["error"]["input_chars"] > 10000
    assert captured.events[-1]["output_summary"]["auto_accepted_record_count"] == 0

    # 2) Sandwiched [small, huge, small]: fails open before dispatching ANY batch (0 provider calls).
    packet = _grouped_phenotype_packet(3, sub_records_per_group=1, quote_chars=200)
    packet["evidence"]["E2"]["verified_quote"] = "q" * 1500
    extra_subs = [
        {
            "record": f"R20{i}",
            "type": "EvidenceQuote",
            "role": "metadata_only",
            "target_id": f"t-extra-{i}",
            "evidence": ["E2"],
            "values": {"mention": f"huge-sub-{i}", "detail": "z" * 500},
            "review": [{"handle": f"DX{i}", "review": "record"}],
        }
        for i in range(6)
    ]
    packet["records"] = packet["records"][:2] + extra_subs + packet["records"][2:]
    with pytest.raises(quick_check.QuickCheckBatchTooLargeError):
        quick_check.prepare_check(packet, request=QUESTION)

    monkeypatch.setattr(reads, "pin_review_packet", lambda *a, **kw: ("pkt-embed-huge", copy.deepcopy(packet), None))
    outcome2 = await quick_check.apply_strict_skip(
        _context(),
        curator_request=QUESTION,
        record=_source(),
        checkpoint_provider=Mock(return_value="ckpt"),
        advance_work=AsyncMock(),
    )
    assert outcome2 is None
    assert decisions.requests == []
    record_spy.assert_not_called()
    assert captured.events[-1]["output_summary"]["status"] == "failed"
    assert captured.events[-1]["output_summary"]["error"]["type"] == "QuickCheckBatchTooLargeError"
    assert len(captured.reports) == 2
