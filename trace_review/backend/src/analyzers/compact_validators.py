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


def unwrap_mirrored_extraction_trace_event(obs: Any) -> dict[str, Any] | None:
    """Return the durable extraction trace event dict from a mirrored Langfuse observation or direct event."""
    if not isinstance(obs, dict):
        return None
    if obs.get("name") == "extraction_trace_event":
        metadata = _mapping(obs.get("metadata"))
        event_payload = _mapping(metadata.get("event_payload"))
        if event_payload:
            return dict(event_payload)
        for key in ("input", "output", "metadata"):
            container = _mapping(obs.get(key))
            if container and ("event_type" in container or "schema_version" in container):
                return dict(container)
        return None
    if "event_type" in obs or "schema_version" in obs:
        return dict(obs)
    return None


def _extract_fast_path_event_payload(obs: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Extract a ``validation_fast_path.decision`` payload from a mirrored or durable trace event."""
    event = unwrap_mirrored_extraction_trace_event(obs)
    if not event or event.get("event_type") != "validation_fast_path.decision":
        return None, None
    event_id = event.get("event_id") if isinstance(event.get("event_id"), str) else None
    out = _mapping(event.get("output_summary"))
    preview = _mapping(out.get("preview")) if "preview" in out else out
    if preview:
        return event_id, preview
    return None, None


_FAST_PATH_CATALOG_REF_ALLOWLIST = (
    "request_id",
    "record_ref",
    "lookup_ref",
    "tool_name",
    "method",
    "outcome",
)

_FAST_PATH_INLINE_SOURCE_ALLOWLIST = (
    "tool_name",
    "method",
    "lookup_status",
)


def _project_inline_fast_path_sources(raw_entries: Any) -> list[dict[str, Any]]:
    """Project event-carried fast-path lookup provenance onto a strict content-free allowlist."""
    if not isinstance(raw_entries, list):
        return []
    projected: list[dict[str, Any]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        meta = {
            key: item[key]
            for key in _FAST_PATH_INLINE_SOURCE_ALLOWLIST
            if isinstance(item.get(key), str) and item.get(key)
        }
        if meta:
            projected.append(
                {
                    "source_kind": "validation_fast_path_lookup",
                    "lookup_metadata": meta,
                }
            )
    return projected


def _project_fast_path_catalog_source(source: dict[str, Any]) -> dict[str, Any]:
    """Project a matched lookup catalog entry onto an explicit content-free allowlist."""
    projected: dict[str, Any] = {
        "source_call_id": source.get("source_call_id"),
    }
    if source.get("source_kind") is not None:
        projected["source_kind"] = source.get("source_kind")
    if source.get("source_observation_id") is not None:
        projected["source_observation_id"] = source.get("source_observation_id")
    catalog = _mapping(source.get("catalog"))
    catalog_refs = {
        key: catalog[key]
        for key in _FAST_PATH_CATALOG_REF_ALLOWLIST
        if isinstance(catalog.get(key), str) and catalog.get(key)
    }
    if catalog_refs:
        projected["catalog_refs"] = catalog_refs
    return projected


def extract_fast_path_decisions(
    observations: list[dict[str, Any]] | None,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Extract ``validation_fast_path.decision`` events as first-class compact decisions.

    Preserves opaque ``vr:`` record references and links them against event-carried
    content-free lookup provenance or observed lookup catalogs without inventing
    finalization tool calls or exposing scientific content.
    """
    if not observations:
        return []

    catalogs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for call in tool_calls or ():
        parsed = _mapping(_mapping(call.get("tool_result")).get("parsed"))
        payload = _mapping(parsed.get("json_data", call.get("output")))
        _index_catalog_payload(
            catalogs,
            payload,
            source_call_id=call.get("call_id") or call.get("id"),
        )

    seen_keys: set[tuple[Any, ...]] = set()
    decisions: list[dict[str, Any]] = []
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        event_id, payload = _extract_fast_path_event_payload(obs)
        if not payload:
            continue
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            continue
        dedupe_key = (
            ("event_id", event_id)
            if event_id
            else (
                "payload",
                payload.get("execution_id"),
                request_id,
                payload.get("mode"),
                payload.get("decision"),
            )
        )
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        references: list[dict[str, Any]] = []
        winner_ref = payload.get("winner_record_ref")
        candidate_scores = payload.get("candidate_scores")
        event_ref_sources = _mapping(payload.get("reference_sources"))
        candidate_refs = (
            list(candidate_scores.keys())
            if isinstance(candidate_scores, dict)
            else []
        )
        if isinstance(winner_ref, str) and winner_ref and winner_ref not in candidate_refs:
            candidate_refs.insert(0, winner_ref)
        for ref in candidate_refs:
            if not isinstance(ref, str) or not ref:
                continue
            inline_sources = _project_inline_fast_path_sources(event_ref_sources.get(ref))
            key = (request_id, "record_ref", ref)
            catalog_sources = list(catalogs.get(key, []))
            distinct_catalog = {json.dumps(source["catalog"], sort_keys=True) for source in catalog_sources}
            if len(distinct_catalog) > 1:
                ref_status = "conflicting"
            elif inline_sources or len(distinct_catalog) == 1:
                ref_status = "matched"
            else:
                ref_status = "unmatched"
            projected_sources = [
                *inline_sources,
                *(_project_fast_path_catalog_source(src) for src in catalog_sources),
            ]
            escaped_ref = ref.replace("~", "~0").replace("/", "~1")
            references.append(
                {
                    "kind": "record_ref",
                    "reference": ref,
                    "decision_path": (
                        "/winner_record_ref"
                        if ref == winner_ref
                        else f"/candidate_scores/{escaped_ref}"
                    ),
                    "role": "selected" if ref == winner_ref else "assessed",
                    "status": ref_status,
                    "sources": projected_sources,
                }
            )

        decision_value = str(payload.get("decision") or "")
        entry: dict[str, Any] = {
            "source_kind": "validation_fast_path",
            "event_id": event_id,
            "observation_id": _obs_id(obs),
            "execution_id": payload.get("execution_id"),
            "request_id": request_id,
            "binding_id": payload.get("binding_id"),
            "mode": payload.get("mode"),
            "provider": payload.get("provider"),
            "model": payload.get("model"),
            "rubric_id": payload.get("rubric_id"),
            "rubric_version": payload.get("rubric_version"),
            "rubric_fingerprint": payload.get("rubric_fingerprint"),
            "decision": decision_value,
            "decision_status": decision_value,
            "escalation_codes": list(payload.get("escalation_codes") or []),
            "winner_record_ref": winner_ref,
            "selected_reason_code": payload.get("selected_reason_code"),
            "candidate_count": payload.get("candidate_count"),
            "order_count": payload.get("order_count"),
            "order_disagreement": bool(payload.get("order_disagreement")),
            "scores": deepcopy(payload.get("scores") or {}),
            "latency_ms": payload.get("latency_ms"),
            "usage": deepcopy(payload.get("usage")),
            "references": references,
        }
        for shadow_key in (
            "validator_agent_status",
            "validator_agent_selected_record_ref",
            "shadow_agreed_with_validator_agent",
        ):
            if shadow_key in payload:
                entry[shadow_key] = payload[shadow_key]
        decisions.append(entry)
    return decisions
