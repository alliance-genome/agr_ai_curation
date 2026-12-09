"""Join compact decision references to observed catalogs, without inventing results."""

from copy import deepcopy
from datetime import datetime, timezone
import json
from typing import Any


def _references(value: Any, path: str = ""):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}/{key.replace('~', '~0').replace('/', '~1')}"
            if key in {"record_ref", "lookup_ref"} and isinstance(child, str):
                yield key, child, child_path
            elif key == "lookup_refs" and isinstance(child, list):
                for index, reference in enumerate(child):
                    if isinstance(reference, str):
                        yield "lookup_ref", reference, f"{child_path}/{index}"
            else:
                yield from _references(child, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _references(child, f"{path}/{index}")


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _top_level_prefetched_lookups_from_payload(value: Any) -> list[dict[str, Any]]:
    """Extract only top-level ``prefetched_lookups`` from a validator request payload."""
    payload = _mapping(value)
    lookups = payload.get("prefetched_lookups")
    if not isinstance(lookups, list):
        return []
    return [entry for entry in lookups if isinstance(entry, dict)]


def _extract_generation_prefetched_lookups(obs: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract prefetched_lookups strictly from a GENERATION observation's request payload.

    Supports raw dict/JSON-string payloads, message lists, and OpenInference/Langfuse
    ``{"messages": [...]}`` wrappers (including JSON-encoded input strings), while
    refusing non-GENERATION spans and arbitrary nested fields so unrelated span content
    cannot forge provenance.
    """
    if str(obs.get("type") or "").upper() != "GENERATION":
        return []
    obs_input = obs.get("input")
    if isinstance(obs_input, str):
        try:
            obs_input = json.loads(obs_input)
        except (ValueError, TypeError):
            return []
    if isinstance(obs_input, dict):
        direct = _top_level_prefetched_lookups_from_payload(obs_input)
        if direct:
            return direct
        messages = obs_input.get("messages")
        if not isinstance(messages, list):
            return []
        obs_input = messages
    if not isinstance(obs_input, list):
        return []
    entries: list[dict[str, Any]] = []
    for message in obs_input:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, (str, dict)):
            entries.extend(_top_level_prefetched_lookups_from_payload(content))
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") in {"input_text", "text", None}:
                    entries.extend(_top_level_prefetched_lookups_from_payload(part.get("text")))
    return entries


def _obs_id(obs: dict[str, Any]) -> str | None:
    for key in ("id", "observationId", "observation_id"):
        val = obs.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _obs_parent_id(obs: dict[str, Any]) -> str | None:
    for key in ("parentObservationId", "parent_observation_id", "parentId", "parent_id"):
        val = obs.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _index_catalog_payload(
    catalogs: dict[tuple[str, str, str], list[dict[str, Any]]],
    payload: Any,
    *,
    source_call_id: Any,
    source_kind: str | None = None,
    source_observation_id: Any = None,
) -> None:
    if not isinstance(payload, dict):
        return
    for collection, kind in (("validator_record_refs", "record_ref"),
                             ("validator_lookup_refs", "lookup_ref")):
        rows = payload.get(collection)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            request, reference = row.get("request_id"), row.get(kind)
            if not isinstance(request, str) or not isinstance(reference, str):
                continue
            key = (request, kind, reference)
            source: dict[str, Any] = {
                "catalog": deepcopy(row),
                "source_call_id": source_call_id,
            }
            if source_kind is not None:
                source["source_kind"] = source_kind
            if source_observation_id is not None:
                source["source_observation_id"] = source_observation_id
            entries = catalogs.setdefault(key, [])
            if source not in entries:
                entries.append(source)


def annotate_compact_validator_calls(
    tool_calls: list[dict[str, Any]],
    *,
    observations: list[dict[str, Any]] | None = None,
) -> None:
    """Add diagnostic joins to time-ordered calls; retain raw input/output exactly.

    Records are scoped by both request and opaque reference. Missing or conflicting
    catalogs remain explicit diagnostic gaps, never canonical scientific findings.
    Later lookups cannot retrospectively ground an earlier decision.
    """
    obs_type_by_id: dict[str, str] = {}
    obs_name_by_id: dict[str, str] = {}
    obs_parent_by_id: dict[str, str] = {}

    def _scope_for_parent(parent_id: str | None, fallback_id: str | None) -> str | None:
        """Promote an OpenInference ``turn`` CHAIN only into its direct parent AGENT span."""
        if parent_id is None:
            return fallback_id
        if obs_type_by_id.get(parent_id) == "CHAIN" and obs_name_by_id.get(parent_id) == "turn":
            agent_parent = obs_parent_by_id.get(parent_id)
            if agent_parent is not None and obs_type_by_id.get(agent_parent) == "AGENT":
                return agent_parent
        return parent_id

    # Scoped prefetch catalogs: scope_id -> list[(obs_dt, obs_parent, obs_id, entry)]
    prefetch_by_scope: dict[str | None, list[tuple[datetime | None, str | None, Any, dict[str, Any]]]] = {}
    if observations:
        # First pass records the full observation type/name/parent graph so scope promotion
        # does not depend on observation ordering.
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            obs_id = _obs_id(obs)
            if obs_id is not None:
                obs_type_by_id[obs_id] = str(obs.get("type") or "").upper()
                obs_name_by_id[obs_id] = str(obs.get("name") or "")
                parent = _obs_parent_id(obs)
                if parent is not None:
                    obs_parent_by_id[obs_id] = parent
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            entries = _extract_generation_prefetched_lookups(obs)
            if not entries:
                continue
            obs_id = _obs_id(obs)
            obs_parent = _obs_parent_id(obs)
            scope = _scope_for_parent(obs_parent, obs_id)
            obs_dt = _parse_iso_timestamp(obs.get("startTime") or obs.get("start_time"))
            bucket = prefetch_by_scope.setdefault(scope, [])
            for entry in entries:
                bucket.append((obs_dt, obs_parent, obs_id, entry))
        for bucket in prefetch_by_scope.values():
            bucket.sort(key=lambda item: (item[0] is None, item[0] or datetime.min.replace(tzinfo=timezone.utc)))

    def _resolve_call_invocation_scope(call: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
        """Resolve a call's owning invocation scope without climbing into outer invocations.

        Returns ``(scope_id, direct_parent_id, call_id)``.
        """
        call_id = _obs_id(call)
        if call_id is not None:
            obs_type = obs_type_by_id.get(call_id)
            parent = obs_parent_by_id.get(call_id)
            if obs_type == "TOOL" and parent and obs_type_by_id.get(parent) == "GENERATION":
                # Child TOOL -> parent GENERATION -> owning invocation span (or GENERATION itself); stop there.
                parent = obs_parent_by_id.get(parent, parent)
            return _scope_for_parent(parent, call_id), parent, call_id
        parent = _obs_parent_id(call)
        return _scope_for_parent(parent, None), parent, None

    catalogs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for call in tool_calls:
        parsed = _mapping(_mapping(call.get("tool_result")).get("parsed"))
        payload = _mapping(parsed.get("json_data", call.get("output")))
        _index_catalog_payload(
            catalogs,
            payload,
            source_call_id=call.get("call_id") or call.get("id"),
        )

        # Build invocation-scoped prefetch catalog for this call (never leaking across
        # unrelated or outer invocations, or future observations).
        call_dt = _parse_iso_timestamp(call.get("time"))
        call_scope, call_parent, call_id = _resolve_call_invocation_scope(call)

        scoped_prefetch_catalogs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        if prefetch_by_scope and call_scope is not None:
            for obs_dt, obs_parent, obs_id, entry in prefetch_by_scope.get(call_scope, ()):
                same_origin = (
                    (call_id is not None and obs_id == call_id)
                    or (call_parent is not None and obs_parent == call_parent)
                    or (call_id is not None and obs_id is not None and obs_parent_by_id.get(call_id) == obs_id)
                )
                if obs_dt is not None and call_dt is not None:
                    if obs_dt > call_dt:
                        continue
                elif not same_origin:
                    # Cross-turn promotion requires parseable timestamps proving precedence.
                    continue
                _index_catalog_payload(
                    scoped_prefetch_catalogs,
                    _mapping(entry.get("result")),
                    source_call_id=entry.get("lookup_ref") or obs_id,
                    source_kind="prefetch",
                    source_observation_id=obs_id,
                )

        arguments = _mapping(call.get("input"))
        is_batch = isinstance(arguments.get("results"), list)
        decisions = arguments.get("results") if is_batch else [arguments.get("result")]
        output_request_id = (
            payload.get("request_id")
            if not is_batch and isinstance(payload.get("request_id"), str)
            else None
        )
        summaries = []
        for decision in decisions:
            if not isinstance(decision, dict):
                continue
            if is_batch:
                request_id = decision.get("request_id")
                if not isinstance(request_id, str):
                    continue
            else:
                decision_request_id = decision.get("request_id")
                request_id = (
                    output_request_id
                    if output_request_id is not None
                    else (decision_request_id if isinstance(decision_request_id, str) else None)
                )
            references = []
            for kind, reference, path in _references(decision):
                key = (request_id, kind, reference) if request_id is not None else None
                sources: list[dict[str, Any]] = []
                if key is not None:
                    for src in scoped_prefetch_catalogs.get(key, []):
                        if src not in sources:
                            sources.append(src)
                    for src in catalogs.get(key, []):
                        if src not in sources:
                            sources.append(src)
                # SDK generation and TOOL observations can expose the same
                # catalog under different observation IDs. Keep both sources,
                # but do not call identical facts conflicting.
                distinct = {json.dumps(source["catalog"], sort_keys=True) for source in sources}
                references.append({"kind": kind, "reference": reference, "decision_path": path,
                    "status": "matched" if len(distinct) == 1 else "conflicting" if sources else "unmatched",
                    "sources": deepcopy(sources)})
            if references:
                summaries.append({"request_id": request_id,
                    "decision_status": decision.get("status"), "references": references})
        if summaries:
            call["compact_validation"] = summaries
