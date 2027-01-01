"""Standard display text for structured curation values in non-JSON outputs.

Domain packs declare how a structured value reads through a display spec on a
model definition or a field (``metadata.display``):

- ``{label: <leaf path>, id: <leaf path>}`` renders "label (id)"; either role is
  optional and each is one (possibly dotted) leaf path, never a list of
  fallbacks. ``state`` plus ``resolved_states`` name an explicit resolution
  leaf. A declared value whose own label and id are empty renders empty.
- ``{label: <key>, id: <key>, mention: <key>}`` declares a resolvable value
  (``src.lib.domain_packs.resolvable_values``): the extracted paper wording
  sits at ``mention`` and the validated identity at ``label``/``id``. A
  resolved value renders "label (id)"; an unresolved one renders the literal
  ``UNRESOLVED`` with neither label nor paper wording in the cell. The paper
  wording is its own field (``<field>.mention``), never part of this cell.
  An optional ``validated: [<key>, ...]`` names further keys only a
  validator fills (e.g. a taxon); they count as identity, and the cell still
  reads "label (id)".
- ``{compose: [<child path>, ...], separator: "; "}`` joins the display text of
  child values (each child carries its own resolved spec). An entry may be a
  mapping ``{path, display}``; one without a path reads the value itself with
  its ``display`` (e.g. "label (id)" followed by other parts).

Without a spec a generic reading applies: a value stored with the contract
state (``resolution_state`` and ``lookup_outcome``) reads as above with the
generic keys; a mapping that merely holds a ``mention`` key is not a
resolvable value; a term-like value holding only one of ``curie|id|identifier`` and
one of ``name|label|display_name`` reads "label (id)"; any other value renders
all its ``key: value`` pairs so nothing is dropped.

A resolvable value's own vocabulary leaves (``resolution_state``,
``lookup_outcome``) carry an internal ``value_labels`` spec so their codes read
in plain words ("Matched", "Not found", ...).

A resolvable value's state is the one stored with it. A value stored before
that contract has no state and reads as unresolved unless the caller applied
the read-time legacy rule (``resolvable_values.effective_payload``) first.
Lists join with "; ", and lists of structured records (or of lists) with " | "
so record boundaries stay visible; a list nested inside a record joins its
items with ", ". CSV, TSV and chat cells therefore never contain JSON or
Python object text; JSON output keeps the raw values.

Validation findings never change a cell: a value reads as it is stored. A
reviewer's doubt about a field is its own export field ("Review uncertainty").
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from src.lib.domain_packs.resolvable_values import (
    CONTRACT_KEYS,
    EXTRACTOR_PROPOSAL_PREFIX,
    UNRESOLVED_DISPLAY,
    has_resolution_state,
    is_resolved,
    resolvable_spec_from_display,
    without_overruled,
)

GENERIC_ID_KEYS = ("curie", "id", "identifier")
GENERIC_LABEL_KEYS = ("name", "label", "display_name")
_EVIDENCE_QUOTE_KEYS = ("verified_quote", "quote", "evidence_quote", "source_quote")
_EVIDENCE_PROVENANCE_KEYS = frozenset({
    "evidence_record_id",
    "source_span_ids",
    "source_fragments",
    "chunk_id",
    "chunk_ids",
    "source_chunk_id",
    "file_id",
    "file_name",
    "document_id",
    "source_document_id",
    "pdf_document_id",
    "spanizer_version",
    "page",
    "page_number",
    "page_label",
    "section",
    "section_title",
    "source_section",
    "subsection",
    "subsection_title",
    "figure_reference",
    "table_reference",
    "anchor",
    "anchor_id",
})
LIST_SEPARATOR = "; "
RECORD_SEPARATOR = " | "
NESTED_SEPARATOR = ", "
UNRESOLVED = "unresolved"
# Cell text for a stored controlled-vocabulary word outside its vocabulary.
INVALID_VOCABULARY_VALUE = "Invalid value"

_log = logging.getLogger(__name__)


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _scalar_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def _first(value: Mapping[str, Any], keys: Sequence[str]) -> str:
    """First non-empty scalar at the given keys; declared keys may be dotted paths."""

    for key in keys:
        candidate = _child(value, key) if "." in str(key) else value.get(key)
        if not _is_empty(candidate) and not isinstance(candidate, (dict, list)):
            return _scalar_text(candidate)
    return ""


def _child(value: Any, path: str) -> Any:
    current = value
    for token in str(path).split("."):
        if isinstance(current, list):
            current = [_child(item, token) for item in current]
            continue
        if not isinstance(current, Mapping):
            return None
        current = current.get(token)
    return current


def _labeled(label: str, identifier: str, unresolved: bool) -> str:
    if unresolved:
        if label and identifier:
            return f"{label} ({identifier}, {UNRESOLVED})"
        return f"{label or identifier} ({UNRESOLVED})"
    if label and identifier:
        return f"{label} ({identifier})"
    return label or identifier


def _pairs_text(value: Mapping[str, Any], marked: bool) -> str:
    parts = []
    for key, item in value.items():
        text = _render(item, None, nested=True, marked=marked)
        if text:
            parts.append(f"{key}: {text}")
    return LIST_SEPARATOR.join(parts)


def _is_evidence_record(value: Mapping[str, Any]) -> bool:
    if _first(value, ("verified_quote",)):
        return True
    return bool(_first(value, _EVIDENCE_QUOTE_KEYS)) and bool(
        set(value).intersection(_EVIDENCE_PROVENANCE_KEYS)
    )


def _format_evidence_location(value: Mapping[str, Any]) -> str:
    page = _first(
        value,
        ("page_label", "page", "page_number", "anchor.page_label", "anchor.page", "anchor.page_number"),
    )
    section = _first(
        value,
        ("section", "section_title", "source_section", "anchor.section_title", "anchor.section"),
    )
    subsection = _first(
        value,
        ("subsection", "subsection_title", "anchor.subsection_title", "anchor.subsection"),
    )
    figure_ref = _first(value, ("figure_reference", "anchor.figure_reference"))
    table_ref = _first(value, ("table_reference", "anchor.table_reference"))

    if section and subsection and subsection != section:
        section_text = f"{section} > {subsection}"
    else:
        section_text = section or subsection

    location_parts: list[str] = []
    if page:
        location_parts.append(f"p. {page}")
    if section_text:
        location_parts.append(section_text)
    if figure_ref:
        location_parts.append(figure_ref)
    if table_ref:
        location_parts.append(table_ref)
    return ", ".join(location_parts)


def _multi_fragment_evidence_groups(
    value: Mapping[str, Any],
    quote: str,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Return per-location fragment groups when fragments cover ``quote`` completely.

    If any fragment omits text or the fragment texts do not cover ``quote``,
    returns no groups (so the caller preserves the full ``verified_quote``)
    along with any distinct fragment locations for explicit attribution.
    """

    raw_fragments = value.get("source_fragments")
    if not isinstance(raw_fragments, Sequence) or isinstance(raw_fragments, (str, bytes)):
        return [], []
    if len(raw_fragments) < 2:
        return [], []

    fragment_items: list[tuple[str, str]] = []
    locations_seen: list[str] = []
    complete_text_coverage = True
    for fragment in raw_fragments:
        if not isinstance(fragment, Mapping):
            complete_text_coverage = False
            continue
        location = _format_evidence_location(fragment)
        if location and location not in locations_seen:
            locations_seen.append(location)
        fragment_text = _first(fragment, ("text", *_EVIDENCE_QUOTE_KEYS))
        if not fragment_text:
            complete_text_coverage = False
            continue
        fragment_items.append((location, fragment_text))

    if not complete_text_coverage or len(fragment_items) < 2:
        return [], locations_seen if len(locations_seen) >= 2 else []

    joined_fragment_text = "\n\n".join(text for _, text in fragment_items)
    if " ".join(joined_fragment_text.split()) != " ".join(quote.split()):
        return [], locations_seen if len(locations_seen) >= 2 else []

    groups: list[tuple[str, str]] = []
    for location, fragment_text in fragment_items:
        if groups and groups[-1][0] == location:
            prev_location, prev_text = groups[-1]
            groups[-1] = (prev_location, f"{prev_text}\n\n{fragment_text}")
        else:
            groups.append((location, fragment_text))

    distinct_locations = {location for location, _ in groups}
    if len(groups) < 2 or not any(distinct_locations):
        return [], []
    return groups, []


def _evidence_record_text(value: Mapping[str, Any]) -> str:
    """Concise curator-facing text for one saved evidence record.

    Shows only human-readable fields (entity, location, verbatim quote) and
    never dumps internal provenance such as file/chunk/span UUIDs or char offsets.
    When an evidence record spans multiple source fragments with distinct
    locations and complete fragment text coverage, each fragment group renders
    with its own location label rather than attributing later fragments to only
    the first fragment's section.
    """

    quote = _first(value, _EVIDENCE_QUOTE_KEYS)
    if not quote:
        return ""
    entity = _first(value, ("entity",))

    fragment_groups, fallback_locations = _multi_fragment_evidence_groups(value, quote)
    if fragment_groups:
        rendered_groups = [
            f'({group_location}) "{group_text}"' if group_location else f'"{group_text}"'
            for group_location, group_text in fragment_groups
        ]
        joined_groups = LIST_SEPARATOR.join(rendered_groups)
        if entity:
            return f"{entity}: {joined_groups}"
        return joined_groups

    location = (
        LIST_SEPARATOR.join(fallback_locations)
        if fallback_locations
        else _format_evidence_location(value)
    )

    if entity and location:
        return f'{entity} ({location}): "{quote}"'
    if location:
        return f'{location}: "{quote}"'
    if entity:
        return f'{entity}: "{quote}"'
    return f'"{quote}"'


def _compose_text(value: Mapping[str, Any], spec: Mapping[str, Any], marked: bool) -> str:
    separator = str(spec.get("separator") or LIST_SEPARATOR)
    parts = []
    for entry in spec["compose"]:
        path = str(entry.get("path") or "") if isinstance(entry, Mapping) else str(entry)
        child_spec = entry.get("display") if isinstance(entry, Mapping) else None
        if path:
            text = _render(_child(value, path), child_spec, nested=True, marked=marked)
        else:
            text = _mapping_text(value, child_spec, marked)
        if text:
            parts.append(text)
    # A composite renders only its declared parts; nothing else substitutes.
    return separator.join(parts)


def _mapping_text(value: Mapping[str, Any], spec: Mapping[str, Any] | None, marked: bool) -> str:
    if spec and spec.get("compose"):
        return _compose_text(value, spec, marked)
    # A declared resolvable value, or a value stored with the contract state;
    # a mapping that merely holds a ``mention`` key is read like any other.
    if (spec and spec.get("mention")) or has_resolution_state(value):
        return _resolvable_text(value, spec)
    if spec and (spec.get("label") or spec.get("id")):
        label = _first(value, [spec["label"]]) if spec.get("label") else ""
        identifier = _first(value, [spec["id"]]) if spec.get("id") else ""
        unresolved = False
        state_key = spec.get("state")
        if state_key:
            state = _child(value, state_key)
            if not _is_empty(state) and _scalar_text(state) not in {
                str(item) for item in spec.get("resolved_states") or []
            }:
                unresolved = True
        # A declared identifier role that is empty while a label exists marks
        # a paper-grounded proposal that was not resolved.
        if spec.get("id") and not identifier and label:
            unresolved = True
        # A declared field renders only its own label and id: when both are
        # empty the cell is empty, never another field such as a mention.
        return _labeled(label, identifier, unresolved and marked) if label or identifier else ""
    # The generic "label (id)" reading only applies to term-like values whose
    # content is exactly one label and/or one identifier; anything more renders
    # every key so no undeclared content (e.g. candidate matches or a second
    # identifier) is dropped from a cell.
    if _is_evidence_record(value):
        return _evidence_record_text(value)
    present = {key for key, item in value.items() if not _is_empty(item)}
    if (
        present
        and present <= set(GENERIC_LABEL_KEYS) | set(GENERIC_ID_KEYS)
        and len(present & set(GENERIC_LABEL_KEYS)) <= 1
        and len(present & set(GENERIC_ID_KEYS)) <= 1
    ):
        label = _first(value, GENERIC_LABEL_KEYS)
        identifier = _first(value, GENERIC_ID_KEYS)
        if label or identifier:
            return _labeled(label, identifier, False)
    return _pairs_text(value, marked)


def _resolvable_text(value: Mapping[str, Any], spec: Mapping[str, Any] | None) -> str:
    """A resolvable value: "label (id)" when resolved, else the literal UNRESOLVED.

    Only the stored state decides; the paper wording is never shown here, so
    an unresolved value never reads as if it were the validated item.
    """

    # A declared resolvable value (mention role) is checked against its own id/label keys.
    identity_keys = (
        resolvable_spec_from_display(spec).identity_keys
        if spec and spec.get("mention")
        else ()
    )
    if not is_resolved(value, identity_keys=identity_keys):
        # Unresolved, stored before the contract, or a stored record that breaks it.
        return UNRESOLVED_DISPLAY
    if spec and (spec.get("label") or spec.get("id")):
        label = _first(value, [spec["label"]]) if spec.get("label") else ""
        identifier = _first(value, [spec["id"]]) if spec.get("id") else ""
        return _labeled(label, identifier, False)
    label = _first(value, GENERIC_LABEL_KEYS)
    identifier = _first(value, GENERIC_ID_KEYS)
    if label or identifier:
        return _labeled(label, identifier, False)
    # Undeclared identity keys: show the validated content, never the paper wording.
    # Neither the extractor's proposals nor an overruled identity is the value.
    identity = {
        key: item
        for key, item in without_overruled(value).items()
        if key not in CONTRACT_KEYS and not str(key).startswith(EXTRACTOR_PROPOSAL_PREFIX)
    }
    return _pairs_text(identity, False)


def display_text(
    value: Any,
    spec: Mapping[str, Any] | None = None,
    *,
    marked: bool = True,
    nested: bool = False,
) -> str:
    """Readable text for one stored value; empty values give "".

    Open validation findings never change the text. ``marked=False`` leaves
    out the unresolved marker that a declared value's own ``state`` leaf, or
    its empty declared identifier, adds (for keys such as map_value lookups).
    ``nested=True`` reads a value that is one item of a list (a split column
    or a list element), so a list value joins its items with ", " as it does
    inside the whole cell.
    """

    return _render(value, spec, nested=nested, marked=marked)


def _render(value: Any, spec: Mapping[str, Any] | None, *, nested: bool, marked: bool) -> str:
    if _is_empty(value):
        return ""
    if isinstance(value, (list, tuple)):
        parts = [text for item in value if (text := _render(item, spec, nested=True, marked=marked))]
        if nested:
            # Items of a list inside a record: " | " and "; " keep their meaning.
            separator = NESTED_SEPARATOR
        elif any(isinstance(item, (Mapping, list, tuple)) for item in value):
            separator = RECORD_SEPARATOR
        else:
            separator = LIST_SEPARATOR
        return separator.join(parts)
    if isinstance(value, Mapping):
        return _mapping_text(value, spec, marked)
    text = _scalar_text(value)
    if spec and spec.get("value_labels"):
        # A controlled-vocabulary leaf (e.g. a lookup outcome) reads in plain words;
        # a stored word outside the vocabulary is marked, never raised on.
        labels = spec["value_labels"]
        if text not in labels:
            _log.warning("Stored value %r is outside its controlled vocabulary", text)
            return f"{INVALID_VOCABULARY_VALUE} ({text})"
        return labels[text]
    return text


__all__ = [
    "display_text",
    "GENERIC_ID_KEYS",
    "GENERIC_LABEL_KEYS",
    "LIST_SEPARATOR",
    "NESTED_SEPARATOR",
    "RECORD_SEPARATOR",
    "UNRESOLVED",
    "UNRESOLVED_DISPLAY",
]
