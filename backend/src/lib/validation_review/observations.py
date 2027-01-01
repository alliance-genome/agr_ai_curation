"""Invocation-local observations of actual review tools, never predicted output."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock


# Read pages of mutable-status snapshots must not manufacture useful progress.
SCIENTIFIC_READ_KINDS = frozenset({
    "baseline", "target", "attempt", "completion", "validation_source_input",
    "review_record_source", "extraction_followup_request", "extraction_contribution",
})
_MUTATING_REVIEW_TOOLS = frozenset({
    "record_validation_review",
    "request_validation_reconsideration",
    "request_targeted_extraction",
    "select_extraction_contribution",
    "decide_record_retirement",
    "validate_selected_extraction_source",
})
_current = ContextVar("validation_review_observations", default=None)


def _tool_call_signature(name, arguments):
    from src.lib.validation_history import store

    normalized = {}
    for key, value in (arguments or {}).items():
        if key == "operation_id":
            continue
        if hasattr(value, "model_dump"):
            normalized[key] = value.model_dump()
        elif isinstance(value, list):
            normalized[key] = [
                item.model_dump() if hasattr(item, "model_dump") else item
                for item in value
            ]
        else:
            normalized[key] = value
    return (name, store.canonical(normalized)[0])


@dataclass
class Observations:
    reads: set[tuple] = field(default_factory=set)
    refusals: dict[tuple, dict] = field(default_factory=dict)
    max_repeated_tool_calls: int | None = None
    _packet_handles: set[str] = field(default_factory=set, repr=False)
    _seen_states: set[str] = field(default_factory=set, repr=False)
    _seen_reads: set[tuple] = field(default_factory=set, repr=False)
    _last_tool_sig: tuple | None = field(default=None, repr=False)
    _consecutive_same_tool: int = field(default=0, repr=False)
    _lock: Lock = field(default_factory=Lock, repr=False)

    def progress(self, signature):
        """Seed once before running, then check novel state or exact scientific reads."""
        with self._lock:
            useful = signature not in self._seen_states or bool(self.reads - self._seen_reads)
            self._seen_states.add(signature)
            self._seen_reads.update(self.reads)
            return useful

    def record_read(self, kind, page):
        if kind not in SCIENTIFIC_READ_KINDS or not page["content"]:
            return
        # Body identity, not newly allocated snapshot IDs, defines the receipt.
        # Complete-body reads stay the same receipt when a normalized source
        # changes only bookkeeping byte width (e.g. prerequisite generation 9→10).
        end = None if page["offset"] == 0 and page.get("next_offset") is None else page["offset"] + len(page["content"])
        key = (page["sha256"], page["offset"], end)
        with self._lock:
            self.reads.add(key)

    def record_tool(self, name, arguments, result, *, _track_repeat=True):
        if not isinstance(result, dict):
            return
        identities = set(arguments.get("target_ids", [])) | set(arguments.get("entry_ids", []))
        contribution = arguments.get("contribution")
        if contribution is not None:
            reference = contribution if isinstance(contribution, dict) else contribution.model_dump()
            identities.add(reference["fact_id"])
        for key in ("target_id", "fact_id", "entry_id"):
            if isinstance(arguments.get(key), str):
                identities.add(arguments[key])
        for entry in arguments.get("entries") or []:
            value = entry if isinstance(entry, dict) else entry.model_dump()
            identities.add(value.get("decision_unit_id") or value["target_id"])
        handles = set()
        for decision in arguments.get("packet_decisions") or []:
            value = decision if isinstance(decision, dict) else decision.model_dump()
            handles.add(f"{arguments.get('packet_id')}:{value['handle']}")
        identities |= handles
        # Never retain free text, evidence bodies, or operation IDs in diagnostics.
        keys = [(name, identity) for identity in sorted(identities)] or [(name, None)]
        is_refusal = result.get("state") in {"not_applied", "conflict", "not_runnable"}
        repeat_exceeded = False
        with self._lock:
            self._packet_handles |= handles
            if (name == "read_review_packet" and arguments.get("packet_id") is None
                    and isinstance(result.get("packet_id"), str) and "records" in result):
                # Pinning a fresh packet supersedes older handles; reading a page
                # of an older packet does not.
                current = result["packet_id"] + ":"
                for key in [key for key in self.refusals
                            if key[1] in self._packet_handles and not key[1].startswith(current)]:
                    del self.refusals[key]
            for key in keys:
                if is_refusal:
                    self.refusals[key] = {
                        "tool": name, "target_id": key[1],
                        "code": result.get("code") or result["reason"], "resource": result.get("resource"),
                    }
                else:
                    self.refusals.pop(key, None)
            if _track_repeat:
                if name in _MUTATING_REVIEW_TOOLS and not is_refusal:
                    self._last_tool_sig = None
                    self._consecutive_same_tool = 0
                else:
                    sig = _tool_call_signature(name, arguments)
                    if sig == self._last_tool_sig:
                        self._consecutive_same_tool += 1
                    else:
                        self._last_tool_sig = sig
                        self._consecutive_same_tool = 1
                    if (self.max_repeated_tool_calls is not None
                            and self._consecutive_same_tool >= self.max_repeated_tool_calls):
                        repeat_exceeded = True
        for outcome in result.get("dependent_work", []):
            # Parent decisions may succeed while a specific dependent cannot
            # run. Track and clear those typed outcomes by the child binding.
            self.record_tool("dependent_validation", {"target_id": outcome["target"]}, outcome,
                             _track_repeat=False)
        if repeat_exceeded:
            from .admission import ReviewStopped

            raise ReviewStopped("repeated_tool_call_limit", resource=name)

    def snapshot(self):
        with self._lock:
            return frozenset(self.reads), list(self.refusals.values())


@contextmanager
def observation_scope(observations):
    token = _current.set(observations)
    try:
        yield observations
    finally:
        _current.reset(token)


def record_read(kind, page):
    observations = _current.get()
    if observations is not None:
        observations.record_read(kind, page)
    return page


def record_tool(name, arguments, result):
    observations = _current.get()
    if observations is not None:
        observations.record_tool(name, arguments, result)
    return result
