"""Configured group-to-provider and taxon mappings for the Alliance package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from agr_ai_curation_runtime import list_groups
from agr_ai_curation_runtime.agr_lookup import LOOKUP_PROVIDER_MAPPING_FAILED


def load_group_provider_metadata(
    groups_loader: Callable[[], Sequence[Any]] | None = None,
) -> Dict[str, Dict[str, Any]]:
    """Build provider metadata from config/groups.yaml."""
    loader = list_groups if groups_loader is None else groups_loader
    mapping: Dict[str, Dict[str, Any]] = {}
    for group in loader():
        group_id = group.group_id
        mapping[group_id] = {
            "abbreviation": group_id,
            "taxon_id": group.taxon,
            "display_name": getattr(group, "name", None) or getattr(group, "display_name", None),
            "species": getattr(group, "species", None),
        }
    return mapping


def provider_taxon_mapping(provider_metadata: Mapping[str, Mapping[str, Any]]) -> Dict[str, str]:
    """Build ``{provider_id: taxon_id}`` for configured groups with a taxon."""
    mapping: Dict[str, str] = {}
    for group_id, metadata in provider_metadata.items():
        taxon = metadata.get("taxon_id")
        if taxon:
            mapping[group_id] = taxon
    return mapping


_PROVIDER_TAXON_ALIASES: Mapping[str, tuple[str, ...]] = {
    # S. cerevisiae species-level taxon used alongside strain S288C (NCBITaxon:559292).
    "SGD": ("NCBITaxon:4932",),
}


def taxon_provider_mapping(
    provider_to_taxon: Mapping[str, str],
    *,
    include_aliases: bool = False,
) -> Dict[str, str]:
    """Build unambiguous reverse ``{taxon_id: provider_id}`` mappings.

    Any taxon associated with more than one configured provider is excluded so
    taxon-only hints never guess an arbitrary provider by config order.
    """
    providers_by_taxon: Dict[str, set[str]] = {}
    for raw_provider, raw_taxon in provider_to_taxon.items():
        provider = str(raw_provider).strip()
        taxon = str(raw_taxon).strip()
        if not provider or not taxon:
            continue
        providers_by_taxon.setdefault(taxon, set()).add(provider)
        if include_aliases:
            for alias_taxon in _PROVIDER_TAXON_ALIASES.get(provider.upper(), ()):
                alias = alias_taxon.strip()
                if alias:
                    providers_by_taxon.setdefault(alias, set()).add(provider)
    return {
        taxon_id: next(iter(providers))
        for taxon_id, providers in providers_by_taxon.items()
        if len(providers) == 1
    }


def load_provider_mapping_state(
    groups_loader: Callable[[], Sequence[Any]] | None = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], Optional[str]]:
    """Load configured provider metadata and ``{provider_id: taxon_id}`` mappings."""
    try:
        provider_metadata = load_group_provider_metadata(groups_loader=groups_loader)
    except Exception:
        # Import can precede any lookup. Only affected invocations report.
        return {}, {}, LOOKUP_PROVIDER_MAPPING_FAILED
    return provider_metadata, provider_taxon_mapping(provider_metadata), None
