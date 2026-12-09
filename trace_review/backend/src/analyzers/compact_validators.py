"""Join compact decision references to observed catalogs, without inventing results."""

from copy import deepcopy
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


def _iter_prefetched_lookups(value: Any):
    """Yield prefetched_lookups entries embedded in a validator invocation input."""
    if isinstance(value, str):
        if "prefetched_lookups" not in value:
            return
        parsed = _mapping(value)
        if parsed:
            yield from _iter_prefetched_lookups(parsed)
        return
    if isinstance(value, dict):
        lookups = value.get("prefetched_lookups")
        if isinstance(lookups, list):
            for entry in lookups:
                if isinstance(entry, dict):
                    yield entry
        for key, child in value.items():
            if key != "prefetched_lookups":
                yield from _iter_prefetched_lookups(child)
        return
    if isinstance(value, list):
        for child in value:
            yield from _iter_prefetched_lookups(child)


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
    prefetch_events: list[tuple[str, Any, dict[str, Any]]] = []
    if observations:
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            obs_time = str(obs.get("startTime") or obs.get("start_time") or "")
            obs_id = obs.get("id")
            for entry in _iter_prefetched_lookups(obs.get("input")):
                prefetch_events.append((obs_time, obs_id, entry))
        prefetch_events.sort(key=lambda item: item[0])

    prefetch_cursor = 0
    catalogs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for call in tool_calls:
        call_time = str(call.get("time") or "")
        while prefetch_cursor < len(prefetch_events):
            obs_time, obs_id, entry = prefetch_events[prefetch_cursor]
            if call_time and obs_time and obs_time > call_time:
                break
            _index_catalog_payload(
                catalogs,
                _mapping(entry.get("result")),
                source_call_id=entry.get("lookup_ref") or obs_id,
                source_kind="prefetch",
                source_observation_id=obs_id,
            )
            prefetch_cursor += 1

        parsed = _mapping(_mapping(call.get("tool_result")).get("parsed"))
        payload = _mapping(parsed.get("json_data", call.get("output")))
        _index_catalog_payload(
            catalogs,
            payload,
            source_call_id=call.get("call_id") or call.get("id"),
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
                sources = catalogs.get((request_id, kind, reference), []) if request_id is not None else []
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
