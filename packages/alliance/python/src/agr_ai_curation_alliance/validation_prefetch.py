"""Alliance-owned deterministic first-pass validation prefetch planner.

Maps Alliance ``DomainValidationRequest`` objects across all 8 DB/API-backed
validator agents (gene, allele, ontology_term, controlled_vocabulary,
data_provider, agm, reference, and composite experimental_condition) into
coalesced read-only ``agr_curation_query`` and ``agr_literature_reference_lookup``
calls for ``ValidationPrefetchCoordinator``.
"""

from __future__ import annotations

from collections import defaultdict
import re
from typing import Any, Mapping, Sequence

from src.lib.domain_packs.validation_prefetch import (
    PrefetchCall,
    PrefetchPlanItem,
    PrefetchRecord,
    canonical_query_key,
)
from src.schemas.domain_validator import DomainValidationRequest

ALLIANCE_PACKAGE_ID = "agr.alliance"

_CURIE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*:[A-Za-z0-9_.:-]+$")

_KNOWN_PROVIDERS = frozenset({"MGI", "FB", "WB", "HGNC", "ZFIN", "RGD", "SGD"})

_SPECIES_TO_PROVIDER = {
    "mouse": "MGI",
    "mus musculus": "MGI",
    "m. musculus": "MGI",
    "murine": "MGI",
    "fly": "FB",
    "drosophila": "FB",
    "drosophila melanogaster": "FB",
    "d. melanogaster": "FB",
    "fruit fly": "FB",
    "worm": "WB",
    "caenorhabditis elegans": "WB",
    "c. elegans": "WB",
    "nematode": "WB",
    "human": "HGNC",
    "homo sapiens": "HGNC",
    "h. sapiens": "HGNC",
    "zebrafish": "ZFIN",
    "danio rerio": "ZFIN",
    "d. rerio": "ZFIN",
    "rat": "RGD",
    "rattus norvegicus": "RGD",
    "r. norvegicus": "RGD",
    "yeast": "SGD",
    "saccharomyces cerevisiae": "SGD",
    "s. cerevisiae": "SGD",
}

_TAXON_TO_PROVIDER = {
    "NCBITaxon:10090": "MGI",
    "NCBITaxon:7227": "FB",
    "NCBITaxon:6239": "WB",
    "NCBITaxon:9606": "HGNC",
    "NCBITaxon:7955": "ZFIN",
    "NCBITaxon:10116": "RGD",
    "NCBITaxon:559292": "SGD",
    "NCBITaxon:4932": "SGD",
}


def _is_curie(val: Any) -> bool:
    return isinstance(val, str) and bool(_CURIE_RE.match(val.strip()))


def _infer_provider(inputs: Mapping[str, Any]) -> str | None:
    for key in ("data_provider_hint", "data_provider", "provider_context"):
        val = str(inputs.get(key) or "").strip().upper()
        if val in _KNOWN_PROVIDERS:
            return val
    for key in ("taxon_hint", "taxon_id", "taxon", "proposed_taxon", "subject_taxon", "term_taxon_id"):
        val = str(inputs.get(key) or "").strip()
        if val in _TAXON_TO_PROVIDER:
            return _TAXON_TO_PROVIDER[val]
    species = str(inputs.get("species") or inputs.get("organism") or "").strip().lower()
    if species:
        for kw, prov in _SPECIES_TO_PROVIDER.items():
            if kw in species:
                return prov
    return None


class AllianceValidationPrefetchPlanner:
    """Deterministic first-pass prefetch planner for Alliance validators."""

    def plan_request(self, request: DomainValidationRequest) -> list[PrefetchPlanItem]:
        agent_id = request.validator_agent.agent_id
        inputs = {**(request.target.input_values or {}), **(request.selected_inputs or {})}
        rid = request.request_id
        pkg = request.validator_agent.package_id or ALLIANCE_PACKAGE_ID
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
                    "limit": 20,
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
            mention = str(inputs.get("mention") or inputs.get("allele_symbol") or "").strip()
            provider = _infer_provider(inputs)
            if _is_curie(mention):
                items.append(PrefetchPlanItem("agr_curation_query", {"method": "get_allele_by_id", "allele_id": mention}, rid, pkg))
            elif mention:
                args = {"method": "search_alleles", "allele_symbol": mention, "limit": 20}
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
                                    "limit": 25,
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
                                    "limit": 25,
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
                        "limit": 25,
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
                                "limit": 25,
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
                    "limit": 20,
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
            for curie_val in curies:
                items.append(
                    PrefetchPlanItem(
                        "agr_curation_query",
                        {"method": "get_ontology_term", "term": curie_val},
                        rid,
                        pkg,
                        bulk_family="ontology_curie",
                        bulk_group="",
                        bulk_value=curie_val,
                    )
                )
            if not _is_curie(merged.get("condition_class_curie")):
                cname = str(merged.get("condition_class_name") or "").strip()
                if cname:
                    items.append(
                        PrefetchPlanItem(
                            "agr_curation_query",
                            {
                                "method": "search_ontology_terms",
                                "term": cname,
                                "ontology_term_type": "ZECOTerm",
                                "include_synonyms": True,
                                "exact_match": False,
                                "limit": 25,
                            },
                            rid,
                            pkg,
                        )
                    )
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
                                "limit": 25,
                            },
                            rid,
                            pkg,
                        )
                    )
            for k, vocab in (("condition_unit", "Unit"), ("condition_quantity", "Quantity")):
                v = str(merged.get(k) or "").strip()
                if v:
                    items.append(
                        PrefetchPlanItem(
                            "agr_curation_query",
                            {
                                "method": "get_vocabulary_term",
                                "vocabulary": vocab,
                                "term_name": v,
                                "include_synonyms": True,
                                "include_obsolete": True,
                                "limit": 20,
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

    def coalesce(self, items: Sequence[PrefetchPlanItem]) -> list[PrefetchCall]:
        by_bulk: dict[tuple[str, str], list[PrefetchPlanItem]] = defaultdict(list)
        singles: list[PrefetchPlanItem] = []

        for item in items:
            if item.bulk_family and item.bulk_value:
                by_bulk[(item.bulk_family, item.bulk_group or "")].append(item)
            else:
                singles.append(item)

        calls: list[PrefetchCall] = []
        seen_keys: set[str] = set()

        for (family, group), group_items in by_bulk.items():
            unique_vals = list(dict.fromkeys(it.bulk_value for it in group_items if it.bulk_value))
            if len(unique_vals) >= 2:
                if family == "gene_search":
                    args: dict[str, Any] = {
                        "method": "search_genes_bulk",
                        "gene_symbols": unique_vals,
                        "include_synonyms": True,
                        "limit": 20,
                    }
                    if group:
                        args["data_provider"] = group
                    calls.append(PrefetchCall("agr_curation_query", args, ALLIANCE_PACKAGE_ID, is_bulk=True))
                    continue
                if family == "allele_search":
                    args = {"method": "search_alleles_bulk", "allele_symbols": unique_vals, "limit": 20}
                    if group:
                        args["data_provider"] = group
                    calls.append(PrefetchCall("agr_curation_query", args, ALLIANCE_PACKAGE_ID, is_bulk=True))
                    continue
                if family == "ontology_curie":
                    calls.append(
                        PrefetchCall(
                            "agr_curation_query",
                            {"method": "get_ontology_terms", "terms": unique_vals},
                            ALLIANCE_PACKAGE_ID,
                            is_bulk=True,
                        )
                    )
                    continue
            singles.extend(group_items)

        for it in singles:
            key = canonical_query_key(it.tool_id, it.arguments)
            if key not in seen_keys:
                seen_keys.add(key)
                calls.append(PrefetchCall(it.tool_id, dict(it.arguments), it.package_id or ALLIANCE_PACKAGE_ID, is_bulk=False))

        return calls

    def matches_bulk_record(self, item: PrefetchPlanItem, record: PrefetchRecord) -> bool:
        if not item.bulk_family or not item.bulk_value:
            return False
        args = record.arguments
        if item.bulk_family == "gene_search" and args.get("method") == "search_genes_bulk":
            return (args.get("data_provider") or "") == (item.bulk_group or "") and item.bulk_value in (
                args.get("gene_symbols") or []
            )
        if item.bulk_family == "allele_search" and args.get("method") == "search_alleles_bulk":
            return (args.get("data_provider") or "") == (item.bulk_group or "") and item.bulk_value in (
                args.get("allele_symbols") or []
            )
        if item.bulk_family == "ontology_curie" and args.get("method") == "get_ontology_terms":
            return item.bulk_value in (args.get("terms") or [])
        return False


ALLIANCE_VALIDATION_PREFETCH_PLANNER = AllianceValidationPrefetchPlanner()
