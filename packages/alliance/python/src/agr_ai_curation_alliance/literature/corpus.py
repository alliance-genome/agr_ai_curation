"""Shared Alliance MOD corpus membership parsing for ABC Literature payloads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any

from agr_ai_curation_alliance.domain_packs.loader import get_alliance_domain_pack

MOD_CORPUS_ASSOCIATIONS_KEY = "mod_corpus_associations"
_TOPIC_ENTITY_TAG_DOMAIN_PACK_ID = "agr.alliance.topic_entity_tag"


@cache
def canonical_alliance_mods() -> frozenset[str]:
    """Return canonical uppercase Alliance MOD abbreviations from the bundled enum."""

    pack = get_alliance_domain_pack(_TOPIC_ENTITY_TAG_DOMAIN_PACK_ID)
    enum = next(
        item
        for item in pack.metadata.enum_definitions
        if item.enum_id == "TopicEntityTagMod"
    )
    return frozenset(
        item.value.strip().upper()
        for item in enum.values
        if isinstance(item.value, str) and item.value.strip()
    )


def parse_mod_corpus_associations(
    payload: Mapping[str, Any],
) -> dict[str, bool | None] | None:
    """Strictly parse ABC ``mod_corpus_associations`` into ``{MOD: True | False | None}``.

    Every entry in the sequence is validated structurally: it must be a mapping
    with a non-empty string ``mod_abbreviation`` and a ``corpus`` key whose value
    is ``True``, ``False``, or ``None``. Any malformed entry invalidates the
    entire payload (returning ``None``) so corrupted responses fail closed rather
    than reporting a misleading corpus status.

    Well-formed entries for non-canonical abbreviations (such as an
    Alliance-level or future MOD abbreviation) are skipped cleanly so untrusted
    or unrecognized labels never leak into curator warnings or trigger false
    invalid-body errors.

    Returns:
        - ``None`` when the field is absent, not a sequence, or contains any
          structurally malformed entry.
        - ``dict[str, bool | None]`` (possibly empty ``{}``) mapping canonical
          Alliance MOD abbreviations to their resolved corpus flag (duplicate
          precedence: ``True > False > None``).
    """

    if MOD_CORPUS_ASSOCIATIONS_KEY not in payload:
        return None
    raw_associations = payload.get(MOD_CORPUS_ASSOCIATIONS_KEY)
    if not isinstance(raw_associations, Sequence) or isinstance(
        raw_associations,
        (str, bytes, bytearray),
    ):
        return None

    valid_mods = canonical_alliance_mods()
    associations: dict[str, bool | None] = {}
    for entry in raw_associations:
        if not isinstance(entry, Mapping):
            return None
        raw_mod = entry.get("mod_abbreviation")
        if not isinstance(raw_mod, str) or not raw_mod.strip():
            return None
        if "corpus" not in entry:
            return None
        raw_corpus = entry["corpus"]
        if raw_corpus is not None and not isinstance(raw_corpus, bool):
            return None

        mod = raw_mod.strip().upper()
        if mod not in valid_mods:
            continue

        if mod not in associations:
            associations[mod] = raw_corpus
        elif raw_corpus is True:
            associations[mod] = True
        elif raw_corpus is False and associations[mod] is None:
            associations[mod] = False

    return associations


def in_corpus_mods_from_associations(
    associations: Mapping[str, bool | None],
) -> tuple[str, ...]:
    """Return sorted canonical MOD abbreviations where ``corpus is True``."""

    valid_mods = canonical_alliance_mods()
    return tuple(
        sorted(
            mod
            for mod, in_corpus in associations.items()
            if in_corpus is True and isinstance(mod, str) and mod in valid_mods
        )
    )


def format_mod_list(mods: Sequence[str], *, conjunction: str) -> str:
    """Format a sequence of MOD abbreviations for plain-language curator notices."""

    if not mods:
        return ""
    if len(mods) == 1:
        return mods[0]
    if len(mods) == 2:
        return f"{mods[0]} {conjunction} {mods[1]}"
    return f"{', '.join(mods[:-1])}, {conjunction} {mods[-1]}"
