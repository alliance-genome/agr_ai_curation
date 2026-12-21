"""Alliance-owned deterministic first-pass validation prefetch planner.

Maps Alliance ``DomainValidationRequest`` objects across all 8 DB/API-backed
validator agents (gene, allele, ontology_term, controlled_vocabulary,
data_provider, agm, reference, and composite experimental_condition) into
coalesced read-only ``agr_curation_query`` and ``agr_literature_reference_lookup``
calls for ``ValidationPrefetchCoordinator``.
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import os
import re
from typing import Any, Mapping, Sequence

from agr_ai_curation_alliance.provider_mappings import (
    load_provider_mapping_state,
    taxon_provider_mapping,
)
from src.lib.domain_packs.validation_prefetch import (
    PrefetchCall,
    PrefetchPlanItem,
    PrefetchRecord,
    canonical_query_key,
)
from src.schemas.domain_validator import DomainValidationRequest

ALLIANCE_PACKAGE_ID = "agr.alliance"

_CURIE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*:[A-Za-z0-9_.:-]+$")

_FAILED_ITEM_STATUSES = frozenset(
    {
        "transient",
        "error",
        "upstream_error",
        "blocked",
        "detail_failure",
        "under_development",
        "invalid_input",
        "unsupported_identifier",
    }
)


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(1, parsed)


def _prefetch_search_limit() -> int:
    return _env_positive_int("VALIDATION_PREFETCH_SEARCH_LIMIT", 20)


def _bulk_symbol_soft_cap() -> int:
    return _env_positive_int("AGR_BULK_SYMBOL_SOFT_CAP", 40)


def _is_curie(val: Any) -> bool:
    return isinstance(val, str) and bool(_CURIE_RE.match(val.strip()))


def _attempts_have_failure(attempts: Any) -> bool:
    if not isinstance(attempts, list):
        return False
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            continue
        for key in ("lookup_status", "status", "outcome"):
            val = str(attempt.get(key) or "").strip().lower()
            if val in _FAILED_ITEM_STATUSES:
                return True
    return False


_CLEAN_ZERO_HIT_STATUSES = frozenset(
    {"ok", "success", "resolved", "not_found", "no_matches", "ambiguous"}
)


def _coverage_blocks_zero_hit(coverage: Any) -> bool:
    """Require affirmative complete zero-hit coverage before treating a lookup as cleanly empty."""
    if not isinstance(coverage, Mapping) or not coverage:
        return True
    if coverage.get("complete") is not True:
        return True
    if (
        coverage.get("source_failed") is True
        or coverage.get("bulk_display_capped") is True
        or coverage.get("result_capped") is True
        or coverage.get("truncated") is True
    ):
        return True
    returned = coverage.get("returned_count")
    if isinstance(returned, bool) or not isinstance(returned, int) or returned != 0:
        return True
    missing = coverage.get("detail_missing_count", 0)
    if isinstance(missing, bool) or not isinstance(missing, int) or missing > 0:
        return True
    return False


def _attempts_are_clean(attempts: Any) -> bool:
    if attempts is None:
        return True
    if not isinstance(attempts, list):
        return False
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            return False
        for key in ("lookup_status", "status", "outcome"):
            raw = attempt.get(key)
            if raw is None or not str(raw).strip():
                continue
            if str(raw).strip().lower() not in _CLEAN_ZERO_HIT_STATUSES:
                return False
    return True


def _payload_result_count(payload: Mapping[str, Any]) -> int | None:
    """Return candidate count for a cleanly completed lookup payload, or None if incomplete/failed."""
    top_status = str(payload.get("status") or "").strip().lower()
    lookup_status = str(payload.get("lookup_status") or "").strip().lower()
    if not top_status and not lookup_status:
        return None
    if top_status and top_status not in _CLEAN_ZERO_HIT_STATUSES:
        return None
    if lookup_status and lookup_status not in _CLEAN_ZERO_HIT_STATUSES:
        return None
    if not _attempts_are_clean(payload.get("lookup_attempts")) or not _attempts_are_clean(
        payload.get("attempts")
    ):
        return None

    top_coverage = payload.get("coverage")

    def _positive_reported_count(mapping: Mapping[str, Any]) -> bool:
        for count_key in ("returned_count", "count"):
            raw_count = mapping.get(count_key)
            if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count > 0:
                return True
        return False

    data = payload.get("data")
    if isinstance(data, list):
        if len(data) > 0:
            return len(data)
        if _coverage_blocks_zero_hit(top_coverage) or _positive_reported_count(payload):
            return None
        return 0
    if isinstance(data, Mapping):
        if "items" in data:
            items = data.get("items")
            if not isinstance(items, list) or not items:
                return None
            total = 0
            for entry in items:
                if not isinstance(entry, Mapping):
                    return None
                entry_status = str(entry.get("status") or "").strip().lower()
                entry_lookup = str(entry.get("lookup_status") or "").strip().lower()
                if not entry_status and not entry_lookup:
                    return None
                if entry_status and entry_status not in _CLEAN_ZERO_HIT_STATUSES:
                    return None
                if entry_lookup and entry_lookup not in _CLEAN_ZERO_HIT_STATUSES:
                    return None
                if not _attempts_are_clean(entry.get("lookup_attempts")) or not _attempts_are_clean(
                    entry.get("attempts")
                ):
                    return None
                results = entry.get("results")
                if not isinstance(results, list):
                    return None
                if len(results) == 0:
                    entry_cov = (
                        entry.get("coverage")
                        if isinstance(entry.get("coverage"), Mapping)
                        else top_coverage
                    )
                    if _coverage_blocks_zero_hit(entry_cov) or _positive_reported_count(entry):
                        return None
                total += len(results)
            if total == 0 and (
                (top_coverage is not None and _coverage_blocks_zero_hit(top_coverage))
                or _positive_reported_count(payload)
            ):
                return None
            return total
        if data:
            return 1
        return None
    if data is None:
        if (
            (lookup_status == "not_found" or top_status == "not_found")
            and not _coverage_blocks_zero_hit(top_coverage)
            and not _positive_reported_count(payload)
        ):
            return 0
        return None
    return None


def _configured_provider_mappings() -> tuple[dict[str, str], dict[str, str]]:
    """Return configured ``(provider_by_upper, taxon_to_provider)`` mappings."""
    _, provider_to_taxon, _ = load_provider_mapping_state()
    provider_by_upper = {
        str(provider).strip().upper(): provider
        for provider in provider_to_taxon
        if str(provider).strip()
    }
    taxon_to_provider = {
        str(taxon).strip(): provider
        for taxon, provider in taxon_provider_mapping(provider_to_taxon).items()
        if str(taxon).strip()
    }
    return provider_by_upper, taxon_to_provider


def _infer_provider(inputs: Mapping[str, Any]) -> str | None:
    """Resolve an unambiguous provider filter from structured provider/taxon fields only."""
    provider_by_upper, taxon_to_provider = _configured_provider_mappings()
    for key in ("data_provider_hint", "data_provider", "provider_context"):
        val = str(inputs.get(key) or "").strip().upper()
        if val:
            return provider_by_upper.get(val)
    for key in ("taxon_hint", "taxon_id", "taxon", "proposed_taxon", "subject_taxon", "term_taxon_id"):
        val = str(inputs.get(key) or "").strip()
        if val:
            return taxon_to_provider.get(val)
    return None


def _collect_owners(items: Sequence[PrefetchPlanItem]) -> frozenset[tuple[str, int]]:
    return frozenset(it.owner_revision for it in items if it.owner_revision is not None)


def _chunked(values: Sequence[str], size: int) -> list[list[str]]:
    return [list(values[i : i + size]) for i in range(0, len(values), size)]


class AllianceValidationPrefetchPlanner:
    """Deterministic first-pass prefetch planner for Alliance validators."""

    def plan_request(self, request: DomainValidationRequest) -> list[PrefetchPlanItem]:
        agent_id = request.validator_agent.agent_id
        inputs = {**(request.target.input_values or {}), **(request.selected_inputs or {})}
        rid = request.request_id
        pkg = request.validator_agent.package_id or ALLIANCE_PACKAGE_ID
        search_limit = _prefetch_search_limit()
        items: list[PrefetchPlanItem] = []

        if agent_id == "gene_validation":
            gene_id = str(inputs.get("proposed_gene_id") or inputs.get("gene_id") or "").strip()
            symbol = str(
                inputs.get("mention") or inputs.get("gene_symbol") or inputs.get("proposed_symbol") or ""
            ).strip()
            provider = _infer_provider(inputs)
            if _is_curie(gene_id):
                items.append(PrefetchPlanItem("agr_curation_query", {"method": "get_gene_by_id", "gene_id": gene_id}, rid, pkg))
            elif _is_curie(symbol):
                items.append(PrefetchPlanItem("agr_curation_query", {"method": "get_gene_by_id", "gene_id": symbol}, rid, pkg))
            elif symbol:
                args: dict[str, Any] = {
                    "method": "search_genes",
                    "gene_symbol": symbol,
                    "include_synonyms": True,
                    "limit": search_limit,
                }
                if provider:
                    args["data_provider"] = provider
                items.append(
                    PrefetchPlanItem(
                        "agr_curation_query",
                        args,
                        rid,
                        pkg,
                        bulk_family="gene_search",
                        bulk_group=provider or "",
                        bulk_value=symbol,
                    )
                )

        elif agent_id == "allele_validation":
            normalized_hint = str(inputs.get("normalized_hint") or "").strip()
            mention = str(inputs.get("mention") or inputs.get("allele_symbol") or "").strip()
            provider = _infer_provider(inputs)
            if _is_curie(normalized_hint):
                items.append(
                    PrefetchPlanItem("agr_curation_query", {"method": "get_allele_by_id", "allele_id": normalized_hint}, rid, pkg)
                )
            elif _is_curie(mention):
                items.append(PrefetchPlanItem("agr_curation_query", {"method": "get_allele_by_id", "allele_id": mention}, rid, pkg))
            elif mention:
                # Omit limit so agr_curation_query's AGR_ALLELE_DISPLAY_LIMIT applies natively.
                args = {"method": "search_alleles", "allele_symbol": mention}
                if provider:
                    args["data_provider"] = provider
                items.append(
                    PrefetchPlanItem(
                        "agr_curation_query",
                        args,
                        rid,
                        pkg,
                        bulk_family="allele_search",
                        bulk_group=provider or "",
                        bulk_value=mention,
                    )
                )

        elif agent_id == "ontology_term_validation":
            curie = str(inputs.get("curie") or "").strip()
            label = str(inputs.get("label") or inputs.get("name") or "").strip()
            terms = inputs.get("terms")
            term_type = str(inputs.get("ontology_term_type") or "").strip() or None
            lookup_method = str(inputs.get("lookup_method") or "").strip() or None
            family = str(inputs.get("ontology_family") or "").strip().lower()
            provider = _infer_provider(inputs)
            go_aspect = str(inputs.get("go_aspect") or "").strip() or None
            exact_match = bool(inputs.get("exact_match"))

            if not term_type and family == "phenotype":
                mappings = inputs.get("provider_taxon_ontology_mappings") or []
                taxon_id = str(inputs.get("taxon_id") or inputs.get("taxon") or "").strip()
                for entry in mappings if isinstance(mappings, list) else []:
                    if isinstance(entry, Mapping):
                        if (provider and entry.get("data_provider") == provider) or (
                            taxon_id and entry.get("taxon_id") == taxon_id
                        ):
                            term_type = entry.get("ontology_term_type")
                            break

            def _add_single_term(t_curie: str, t_label: str) -> None:
                if _is_curie(t_curie):
                    a: dict[str, Any] = {"method": "get_ontology_term", "term": t_curie}
                    if term_type:
                        a["ontology_term_type"] = term_type
                    items.append(
                        PrefetchPlanItem(
                            "agr_curation_query",
                            a,
                            rid,
                            pkg,
                            bulk_family="ontology_curie",
                            bulk_group="",
                            bulk_value=t_curie,
                        )
                    )
                    return
                if not t_label:
                    return
                if _is_curie(t_label):
                    a = {"method": "get_ontology_term", "term": t_label}
                    if term_type:
                        a["ontology_term_type"] = term_type
                    items.append(
                        PrefetchPlanItem(
                            "agr_curation_query",
                            a,
                            rid,
                            pkg,
                            bulk_family="ontology_curie",
                            bulk_group="",
                            bulk_value=t_label,
                        )
                    )
                    return
                # Omit limit on ontology searches so agr_curation_query honors
                # AGR_ONTOLOGY_SEARCH_MIN_LIMIT natively.
                if lookup_method == "search_anatomy_terms" or (family == "anatomy" and provider):
                    if provider:
                        items.append(
                            PrefetchPlanItem(
                                "agr_curation_query",
                                {
                                    "method": "search_anatomy_terms",
                                    "term": t_label,
                                    "data_provider": provider,
                                    "include_synonyms": True,
                                    "exact_match": exact_match,
                                },
                                rid,
                                pkg,
                            )
                        )
                elif lookup_method == "search_life_stage_terms" or (family == "life_stage" and provider):
                    if provider:
                        items.append(
                            PrefetchPlanItem(
                                "agr_curation_query",
                                {
                                    "method": "search_life_stage_terms",
                                    "term": t_label,
                                    "data_provider": provider,
                                    "include_synonyms": True,
                                    "exact_match": exact_match,
                                },
                                rid,
                                pkg,
                            )
                        )
                elif lookup_method == "search_go_terms" or family == "go":
                    a = {
                        "method": "search_go_terms",
                        "term": t_label,
                        "include_synonyms": True,
                        "exact_match": exact_match,
                    }
                    if go_aspect:
                        a["go_aspect"] = go_aspect
                    items.append(PrefetchPlanItem("agr_curation_query", a, rid, pkg))
                elif term_type:
                    items.append(
                        PrefetchPlanItem(
                            "agr_curation_query",
                            {
                                "method": "search_ontology_terms",
                                "term": t_label,
                                "ontology_term_type": term_type,
                                "include_synonyms": True,
                                "exact_match": exact_match,
                            },
                            rid,
                            pkg,
                        )
                    )

            if isinstance(terms, list) and terms:
                curies_only: list[str] = []
                for entry in terms:
                    if isinstance(entry, str):
                        if _is_curie(entry):
                            curies_only.append(entry.strip())
                        else:
                            _add_single_term("", entry.strip())
                    elif isinstance(entry, Mapping):
                        ec = str(entry.get("curie") or "").strip()
                        el = str(entry.get("label") or entry.get("name") or "").strip()
                        if _is_curie(ec):
                            curies_only.append(ec)
                        else:
                            _add_single_term(ec, el)
                for c in dict.fromkeys(curies_only):
                    _add_single_term(c, "")
            else:
                _add_single_term(curie, label)

        elif agent_id == "controlled_vocabulary_validation":
            vocab = str(inputs.get("vocabulary") or "").strip()
            term_name = str(inputs.get("term_name") or inputs.get("term") or inputs.get("abbreviation") or "").strip()
            subset = inputs.get("subset")
            if vocab and term_name:
                args = {
                    "method": "get_vocabulary_term",
                    "vocabulary": vocab,
                    "term_name": term_name,
                    "include_synonyms": True,
                    "include_obsolete": True,
                    "limit": search_limit,
                }
                if subset:
                    args["subset"] = subset
                items.append(PrefetchPlanItem("agr_curation_query", args, rid, pkg))

        elif agent_id == "data_provider_validation":
            abbr = str(inputs.get("abbreviation") or inputs.get("data_provider") or "").strip()
            pname = str(inputs.get("provider_name") or "").strip()
            taxon = str(inputs.get("taxon_id") or inputs.get("taxon") or "").strip()
            if abbr or pname or taxon:
                args = {"method": "get_data_provider"}
                if abbr:
                    args["abbreviation"] = abbr
                if pname:
                    args["provider_name"] = pname
                if taxon:
                    args["taxon_id"] = taxon
                items.append(PrefetchPlanItem("agr_curation_query", args, rid, pkg))

        elif agent_id == "agm_validation":
            subj_id = str(inputs.get("subject_identifier") or "").strip()
            subj_label = str(inputs.get("subject_label") or "").strip()
            taxon = str(inputs.get("taxon") or "").strip()
            provider = _infer_provider(inputs)
            if subj_id:
                items.append(
                    PrefetchPlanItem(
                        "agr_curation_query",
                        {"method": "map_entity_curies_to_info", "entity_type": "agm", "entity_curies": [subj_id]},
                        rid,
                        pkg,
                    )
                )
            elif subj_label and (taxon or provider):
                args = {"method": "map_entity_names_to_curies", "entity_type": "agm", "entity_names": [subj_label]}
                if taxon:
                    args["taxon_id"] = taxon
                elif provider:
                    args["data_provider"] = provider
                items.append(PrefetchPlanItem("agr_curation_query", args, rid, pkg))

        elif agent_id == "reference_validation":
            # Use structured identifiers and title only; leave raw citation wording
            # (reference_mention) to the validator LLM per reference/prompt.yaml.
            for key in ("reference_id", "curie", "pmid", "doi", "title"):
                val = str(inputs.get(key) or "").strip()
                if val:
                    items.append(
                        PrefetchPlanItem(
                            "agr_literature_reference_lookup",
                            {"method": "get_literature_reference", "identifier": val},
                            rid,
                            pkg,
                        )
                    )
                    break

        elif agent_id == "experimental_condition_validation":
            bundle = inputs.get("condition_components") if isinstance(inputs.get("condition_components"), Mapping) else {}
            merged = {**bundle, **inputs}
            curies: list[str] = []
            for k in (
                "condition_class_curie",
                "condition_id_curie",
                "condition_chemical_curie",
                "condition_taxon_curie",
                "taxon_id",
                "taxon",
            ):
                v = str(merged.get(k) or "").strip()
                if _is_curie(v) and v not in curies:
                    curies.append(v)
            # Keep distinct component CURIE lookups separate (no bulk_family="ontology_curie")
            # so each component gets its own component-specific lookup_ref and outcome in the
            # composite experimental-condition ledger.
            for curie_val in curies:
                items.append(
                    PrefetchPlanItem(
                        "agr_curation_query",
                        {"method": "get_ontology_term", "term": curie_val},
                        rid,
                        pkg,
                    )
                )
            # Note: name-only condition_class_name may belong to ZECO, XCO, or MMO, so
            # we leave ambiguous class-name search to the validator rather than guessing
            # a single ontology_term_type. Chemical names cleanly map to CHEBITerm.
            if not _is_curie(merged.get("condition_chemical_curie")):
                chem = str(merged.get("condition_chemical_name") or merged.get("chemical_name") or "").strip()
                if chem:
                    items.append(
                        PrefetchPlanItem(
                            "agr_curation_query",
                            {
                                "method": "search_ontology_terms",
                                "term": chem,
                                "ontology_term_type": "CHEBITerm",
                                "include_synonyms": True,
                                "exact_match": False,
                            },
                            rid,
                            pkg,
                        )
                    )
            dp = str(merged.get("data_provider_abbreviation") or merged.get("data_provider") or "").strip()
            if dp:
                items.append(
                    PrefetchPlanItem("agr_curation_query", {"method": "get_data_provider", "abbreviation": dp}, rid, pkg)
                )

        return items

    def plan_zero_hit_fallback(
        self,
        request: DomainValidationRequest,
        attempt_results: Sequence[Mapping[str, Any]],
    ) -> list[PrefetchPlanItem]:
        """Plan a single deterministic fallback ``search_genes`` when primary search returned 0 hits."""
        if request.validator_agent.agent_id != "gene_validation" or not attempt_results:
            return []
        for result in attempt_results:
            if not isinstance(result, Mapping):
                return []
            count = _payload_result_count(result)
            if count is None or count > 0:
                return []

        inputs = {**(request.target.input_values or {}), **(request.selected_inputs or {})}
        gene_id = str(inputs.get("proposed_gene_id") or inputs.get("gene_id") or "").strip()
        mention = str(inputs.get("mention") or "").strip()
        if _is_curie(gene_id) or not mention or _is_curie(mention):
            return []

        proposed_symbol = str(inputs.get("proposed_symbol") or "").strip()
        if (
            not proposed_symbol
            or _is_curie(proposed_symbol)
            or proposed_symbol.casefold() == mention.casefold()
        ):
            return []
        fallback_symbol = proposed_symbol

        provider = _infer_provider(inputs)
        args: dict[str, Any] = {
            "method": "search_genes",
            "gene_symbol": fallback_symbol,
            "include_synonyms": True,
            "limit": _prefetch_search_limit(),
        }
        if provider:
            args["data_provider"] = provider
        rid = request.request_id
        pkg = request.validator_agent.package_id or ALLIANCE_PACKAGE_ID
        return [PrefetchPlanItem("agr_curation_query", args, rid, pkg)]

    def coalesce(self, items: Sequence[PrefetchPlanItem]) -> list[PrefetchCall]:
        by_bulk: dict[tuple[str, str], list[PrefetchPlanItem]] = defaultdict(list)
        singles: list[PrefetchPlanItem] = []

        for item in items:
            if item.bulk_family and item.bulk_value:
                by_bulk[(item.bulk_family, item.bulk_group or "")].append(item)
            else:
                singles.append(item)

        calls: list[PrefetchCall] = []
        cap = _bulk_symbol_soft_cap()
        search_limit = _prefetch_search_limit()

        for (family, group), group_items in by_bulk.items():
            if family == "gene_search":
                # search_genes_bulk deduplicates case-insensitively on the provider side,
                # so keep conflicting case variants (e.g. "Shh" vs "SHH") separate so
                # every request's exact input string appears in data.items[].input.
                primary_by_lower: dict[str, str] = {}
                bulk_eligible: list[PrefetchPlanItem] = []
                for it in group_items:
                    val = it.bulk_value or ""
                    low = val.lower()
                    if low not in primary_by_lower:
                        primary_by_lower[low] = val
                        bulk_eligible.append(it)
                    elif primary_by_lower[low] == val:
                        bulk_eligible.append(it)
                    else:
                        singles.append(it)
                unique_vals = list(dict.fromkeys(it.bulk_value for it in bulk_eligible if it.bulk_value))
                if len(unique_vals) >= 2:
                    for chunk in _chunked(unique_vals, cap):
                        chunk_set = set(chunk)
                        chunk_items = [it for it in bulk_eligible if it.bulk_value in chunk_set]
                        if len(chunk) == 1:
                            singles.extend(chunk_items)
                            continue
                        args: dict[str, Any] = {
                            "method": "search_genes_bulk",
                            "gene_symbols": chunk,
                            "include_synonyms": True,
                            "limit": search_limit,
                        }
                        if group:
                            args["data_provider"] = group
                        calls.append(
                            PrefetchCall(
                                "agr_curation_query",
                                args,
                                ALLIANCE_PACKAGE_ID,
                                is_bulk=True,
                                owner_revisions=_collect_owners(chunk_items),
                                source_items=tuple(chunk_items),
                            )
                        )
                    continue
                singles.extend(bulk_eligible)
                continue

            unique_vals = list(dict.fromkeys(it.bulk_value for it in group_items if it.bulk_value))
            if len(unique_vals) >= 2:
                if family == "allele_search":
                    for chunk in _chunked(unique_vals, cap):
                        chunk_set = set(chunk)
                        chunk_items = [it for it in group_items if it.bulk_value in chunk_set]
                        if len(chunk) == 1:
                            singles.extend(chunk_items)
                            continue
                        args = {"method": "search_alleles_bulk", "allele_symbols": chunk}
                        if group:
                            args["data_provider"] = group
                        calls.append(
                            PrefetchCall(
                                "agr_curation_query",
                                args,
                                ALLIANCE_PACKAGE_ID,
                                is_bulk=True,
                                owner_revisions=_collect_owners(chunk_items),
                                source_items=tuple(chunk_items),
                            )
                        )
                    continue
                if family == "ontology_curie":
                    for chunk in _chunked(unique_vals, cap):
                        chunk_set = set(chunk)
                        chunk_items = [it for it in group_items if it.bulk_value in chunk_set]
                        if len(chunk) == 1:
                            singles.extend(chunk_items)
                            continue
                        calls.append(
                            PrefetchCall(
                                "agr_curation_query",
                                {"method": "get_ontology_terms", "terms": chunk},
                                ALLIANCE_PACKAGE_ID,
                                is_bulk=True,
                                owner_revisions=_collect_owners(chunk_items),
                                source_items=tuple(chunk_items),
                            )
                        )
                    continue
            singles.extend(group_items)

        single_groups: dict[str, list[PrefetchPlanItem]] = {}
        for it in singles:
            key = canonical_query_key(it.tool_id, it.arguments)
            single_groups.setdefault(key, []).append(it)
        for grouped in single_groups.values():
            rep = grouped[0]
            calls.append(
                PrefetchCall(
                    rep.tool_id,
                    dict(rep.arguments),
                    rep.package_id or ALLIANCE_PACKAGE_ID,
                    is_bulk=False,
                    owner_revisions=_collect_owners(grouped),
                    source_items=tuple(grouped),
                )
            )

        return calls

    def matches_bulk_record(self, item: PrefetchPlanItem, record: PrefetchRecord) -> bool:
        if not item.bulk_family or not item.bulk_value:
            return False
        args = record.arguments
        payload = record.payload
        if not isinstance(payload, Mapping):
            return False
        if str(payload.get("status") or "").strip().lower() == "error":
            return False

        if item.bulk_family in {"gene_search", "allele_search"}:
            expected_method = "search_genes_bulk" if item.bulk_family == "gene_search" else "search_alleles_bulk"
            if args.get("method") != expected_method:
                return False
            if (args.get("data_provider") or "") != (item.bulk_group or ""):
                return False
            target = item.bulk_value.strip() if item.bulk_family == "allele_search" else item.bulk_value
            coverage = payload.get("coverage")
            if isinstance(coverage, Mapping):
                skipped = coverage.get("input_cap_skipped") or []
                if target in skipped or item.bulk_value in skipped:
                    return False
            data = payload.get("data")
            items_list = data.get("items") if isinstance(data, Mapping) else None
            if not isinstance(items_list, list):
                return False
            for entry in items_list:
                if not isinstance(entry, Mapping):
                    continue
                if entry.get("input") == target:
                    item_lookup = str(entry.get("lookup_status") or "").strip().lower()
                    item_status = str(entry.get("status") or "").strip().lower()
                    if (
                        item_lookup in _FAILED_ITEM_STATUSES
                        or item_status in _FAILED_ITEM_STATUSES
                        or _attempts_have_failure(entry.get("lookup_attempts"))
                        or _attempts_have_failure(entry.get("attempts"))
                    ):
                        return False
                    results_list = entry.get("results")
                    if not isinstance(results_list, list):
                        return False
                    # Reject bulk groups truncated by a cross-group display cap so a
                    # database hit cannot turn into an empty not_found result.
                    before_cap = entry.get("match_total_before_cap")
                    if before_cap is None and isinstance(entry.get("coverage"), Mapping):
                        before_cap = entry["coverage"].get("match_total_before_cap")
                    if isinstance(before_cap, int) and before_cap > len(results_list):
                        return False
                    return True
            return False

        if item.bulk_family == "ontology_curie" and args.get("method") == "get_ontology_terms":
            rows = payload.get("data")
            if not isinstance(rows, list):
                return False
            if any(not isinstance(r, Mapping) or not isinstance(r.get("curie"), str) or not r["curie"].strip() for r in rows):
                return False
            return item.bulk_value in (args.get("terms") or [])

        return False

    def scope_bulk_record_for_request(
        self,
        items: Sequence[PrefetchPlanItem],
        record: PrefetchRecord,
        *,
        view_payload: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, str], dict[str, str]] | None:
        """Return ``(scoped_payload, ledger_path_remap, view_path_remap)`` for a bulk record.

        The lookup ledger retains the actual bulk call identity, arguments, unmodified
        source payload, and true indices in ``record.payload`` (``ledger_path_remap``),
        while the model-view catalog uses exact indices into ``view_payload``
        (``view_path_remap``) so paged views and JSON pointers stay consistent.
        """
        method = record.arguments.get("method")
        if method in {"search_genes_bulk", "search_alleles_bulk"}:
            wanted_inputs = {
                (it.bulk_value.strip() if method == "search_alleles_bulk" else it.bulk_value)
                for it in items
                if it.bulk_value
            }
            data = record.payload.get("data")
            raw_items = data.get("items") if isinstance(data, Mapping) else None
            if not isinstance(raw_items, list):
                return None

            view_index_by_input: dict[str, int] = {}
            view_data = view_payload.get("data") if isinstance(view_payload, Mapping) else None
            view_items = view_data.get("items") if isinstance(view_data, Mapping) else None
            if isinstance(view_items, list):
                for v_idx, v_entry in enumerate(view_items):
                    if isinstance(v_entry, Mapping) and isinstance(v_entry.get("input"), str):
                        view_index_by_input.setdefault(v_entry["input"], v_idx)

            scoped_items: list[dict[str, Any]] = []
            ledger_remap: dict[str, str] = {}
            view_remap: dict[str, str] = {}
            total_results = 0
            for orig_idx, entry in enumerate(raw_items):
                if not isinstance(entry, Mapping):
                    continue
                entry_input = entry.get("input")
                if entry_input not in wanted_inputs:
                    continue
                results_val = entry.get("results")
                if not isinstance(results_val, list):
                    raise ValueError("Bulk item results must be a list")
                scoped_idx = len(scoped_items)
                scoped_items.append(deepcopy(dict(entry)))
                total_results += len(results_val)
                ledger_remap[f"/data/items/{scoped_idx}/"] = f"/data/items/{orig_idx}/"
                v_idx = view_index_by_input.get(entry_input, orig_idx)
                view_remap[f"/data/items/{scoped_idx}/"] = f"/data/items/{v_idx}/"

            statuses = [
                str(entry.get("lookup_status") or "").strip().lower()
                for entry in scoped_items
                if entry.get("lookup_status")
            ]
            scoped_status = (
                statuses[0]
                if len(statuses) == 1
                else ("ok" if total_results > 0 else "not_found")
            )
            scoped_payload = self._clean_bulk_diagnostics(record.payload)
            # Emit only scoped items (dropping bulk-wide summary fields like total_matches / resolved_count).
            scoped_payload["data"] = {"items": scoped_items}
            scoped_payload["returned_count"] = total_results
            scoped_payload["count"] = total_results
            if method == "search_alleles_bulk" and scoped_items:
                from .tools.agr_lookup import allele_bulk_lookup_status
                scoped_status = allele_bulk_lookup_status(scoped_items, inputs_skipped=False)
                scoped_payload["lookup_status"] = scoped_status
                scoped_payload["failure_classification"] = scoped_status
            else:
                scoped_payload["lookup_status"] = scoped_status
                if len(scoped_items) == 1 and isinstance(scoped_items[0].get("coverage"), Mapping):
                    scoped_payload["coverage"] = deepcopy(dict(scoped_items[0]["coverage"]))
            return scoped_payload, ledger_remap, view_remap

        if method == "get_ontology_terms":
            expected_by_curie: dict[str, set[str | None]] = defaultdict(set)
            for it in items:
                if it.bulk_value:
                    expected_by_curie[it.bulk_value].add(it.arguments.get("ontology_term_type"))
            rows = record.payload.get("data")
            if not isinstance(rows, list):
                raise ValueError("Bulk ontology response data must be a list")
            for row in rows:
                if not isinstance(row, Mapping) or not isinstance(row.get("curie"), str) or not row["curie"].strip():
                    raise ValueError("Bulk ontology response rows must be ontology mappings with curie")

            view_index_by_curie: dict[str, int] = {}
            view_rows = view_payload.get("data") if isinstance(view_payload, Mapping) else None
            if isinstance(view_rows, list):
                for v_idx, v_row in enumerate(view_rows):
                    if isinstance(v_row, Mapping) and isinstance(v_row.get("curie"), str):
                        view_index_by_curie.setdefault(v_row["curie"], v_idx)

            matched_rows: list[dict[str, Any]] = []
            ledger_remap = {}
            view_remap = {}
            if isinstance(rows, list):
                for orig_idx, row in enumerate(rows):
                    if not isinstance(row, Mapping):
                        continue
                    curie = row.get("curie")
                    if curie not in expected_by_curie:
                        continue
                    allowed_types = expected_by_curie[curie]
                    if None in allowed_types or row.get("ontology_type") in allowed_types:
                        scoped_idx = len(matched_rows)
                        matched_rows.append(deepcopy(dict(row)))
                        ledger_remap[f"/data/{scoped_idx}"] = f"/data/{orig_idx}"
                        v_idx = view_index_by_curie.get(curie, orig_idx)
                        view_remap[f"/data/{scoped_idx}"] = f"/data/{v_idx}"

            scoped_payload = self._clean_bulk_diagnostics(record.payload)
            scoped_payload["data"] = matched_rows
            scoped_payload["count"] = len(matched_rows)
            scoped_payload["returned_count"] = len(matched_rows)
            scoped_payload["lookup_status"] = "ok" if matched_rows else "not_found"
            return scoped_payload, ledger_remap, view_remap

        return None

    @staticmethod
    def _clean_bulk_diagnostics(payload: Mapping[str, Any]) -> dict[str, Any]:
        """Copy payload without bulk-wide diagnostics that could contradict a scoped view."""
        cleaned = deepcopy(dict(payload))
        for key in (
            "lookup_attempts",
            "attempts",
            "candidate_count",
            "explanation",
            "message",
            "warnings",
            "failure_classification",
        ):
            cleaned.pop(key, None)
        return cleaned

    def scope_bulk_view(
        self,
        items: Sequence[PrefetchPlanItem],
        record: PrefetchRecord,
    ) -> dict[str, Any] | None:
        """Return a model-view payload containing only rows relevant to this validator call."""
        result = self.scope_bulk_record_for_request(items, record)
        if result is None:
            return None
        return result[0]


ALLIANCE_VALIDATION_PREFETCH_PLANNER = AllianceValidationPrefetchPlanner()
