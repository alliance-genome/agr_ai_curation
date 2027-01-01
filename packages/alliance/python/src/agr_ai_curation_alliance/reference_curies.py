"""Canonical reference CURIE normalization shared by allele extraction and lookup."""

from __future__ import annotations

import re
from typing import Optional

_BARE_PMID_RE = re.compile(r"^\d+$")
_PMID_PREFIX_RE = re.compile(r"^pmid\s*:?\s*(\d+)$", re.IGNORECASE)
_PMCID_PREFIX_RE = re.compile(r"^(?:pmcid|pmc)\s*:?\s*(pmc\d+)$", re.IGNORECASE)
_BARE_PMC_RE = re.compile(r"^(pmc\d+)$", re.IGNORECASE)
_DOI_PREFIX_RE = re.compile(
    r"^(?:doi\s*:\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/\S+)$",
    re.IGNORECASE,
)
_BARE_DOI_RE = re.compile(r"^(10\.\d{4,9}/\S+)$")
_GENERIC_REFERENCE_CURIE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_.-]*)\s*:\s*(\S+)$")
_UPPERCASE_REFERENCE_PREFIXES = frozenset(
    {"PMID", "PMCID", "AGRKB", "MGI", "DOI", "FB", "WB", "ZFIN", "RGD", "SGD", "J"}
)


def normalize_reference_curie(raw: Optional[str], *, strict: bool = True) -> Optional[str]:
    """Normalize a cited reference identifier into a canonical CURIE.

    Accepts PMID/AGRKB/MGI/DOI/PMCID/MOD CURIEs, bare numeric PMIDs (``PMID:<digits>``),
    bare ``PMC<digits>`` IDs (``PMCID:PMC<digits>``), and bare or URL-prefixed DOIs
    (``DOI:10...``). Preserves suffix case so mixed-case identifiers (such as DOIs,
    FlyBase ``FBrf``, and WormBase ``WBPaper`` IDs) remain exact for indexed DB lookups.

    When ``strict=True`` (default), unrecognized bare text returns ``None``.
    When ``strict=False``, unrecognized non-empty text is returned stripped as-is.
    """
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _BARE_PMID_RE.fullmatch(cleaned):
        return f"PMID:{cleaned}"
    pmid_match = _PMID_PREFIX_RE.fullmatch(cleaned)
    if pmid_match:
        return f"PMID:{pmid_match.group(1)}"
    pmcid_match = _PMCID_PREFIX_RE.fullmatch(cleaned)
    if pmcid_match:
        return f"PMCID:{pmcid_match.group(1).upper()}"
    bare_pmc = _BARE_PMC_RE.fullmatch(cleaned)
    if bare_pmc:
        return f"PMCID:{bare_pmc.group(1).upper()}"
    doi_match = _DOI_PREFIX_RE.fullmatch(cleaned)
    if doi_match:
        return f"DOI:{doi_match.group(1)}"
    bare_doi = _BARE_DOI_RE.fullmatch(cleaned)
    if bare_doi:
        return f"DOI:{bare_doi.group(1)}"
    generic_match = _GENERIC_REFERENCE_CURIE_RE.fullmatch(cleaned)
    if generic_match:
        prefix, suffix = generic_match.group(1), generic_match.group(2)
        if prefix.upper() in _UPPERCASE_REFERENCE_PREFIXES:
            prefix = prefix.upper()
        return f"{prefix}:{suffix}"
    return None if strict else cleaned


__all__ = ["normalize_reference_curie"]
