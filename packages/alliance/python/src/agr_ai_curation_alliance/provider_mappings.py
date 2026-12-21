"""Configured group-to-provider and taxon mappings for the Alliance package."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from agr_ai_curation_runtime import list_groups

logger = logging.getLogger(__name__)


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


def taxon_provider_mapping(provider_to_taxon: Mapping[str, str]) -> Dict[str, str]:
    """Build reverse ``{taxon_id: provider_id}`` mapping from provider-to-taxon mappings."""
    return {taxon_id: provider_id for provider_id, taxon_id in provider_to_taxon.items()}


def load_provider_mapping_state(
    groups_loader: Callable[[], Sequence[Any]] | None = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], Optional[str]]:
    """Load configured provider metadata and ``{provider_id: taxon_id}`` mappings."""
    try:
        provider_metadata = load_group_provider_metadata(groups_loader=groups_loader)
    except Exception as exc:
        logger.error("Failed to load group-to-taxon mappings: %s", exc)
        return {}, {}, str(exc)
    return provider_metadata, provider_taxon_mapping(provider_metadata), None
