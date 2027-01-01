"""Alliance's schema-exported compact-runtime factory and lookup capture."""

from copy import deepcopy
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
import re
import json

from src.lib.domain_packs.compact_runtime import CapturedValidatorLookup, CompactValidatorRuntime
from src.schemas.domain_validator import DomainValidationRequest, ValidatorCandidate, ValidatorLookupAttempt
from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord

from .compact_validation import canonical_record, source_record_entries
from .tools.agr_lookup import (
    allele_bulk_lookup_status,
    gene_bulk_lookup_status,
    non_context_request_inputs,
    scoped_bulk_coverage,
    scoped_input_cap_skips,
    select_gene_query,
)


LOOKUP_TOOLS = frozenset({"agr_curation_query", "agr_literature_reference_lookup", "go_api_call",
                          "quickgo_api_call", "chebi_api_call", "alliance_api_call"})


def build_compact_validator_runtime(
    requests,
    *,
    result_schema,
    profile_request_ids=(),
    input_text=None,
    evidence=(),
    authenticated_groups=None,
):
    """Exported by each Alliance validator schema; backend stays package-neutral."""
    from .compact_conditions import condition_decision_contract
    from .compact_contracts import simple_decision_contract
    from .compact_policy import policy_decision_contract

    standalone = requests is None
    if standalone:
        owners = {
            "GeneResultEnvelope": "gene_validation", "AlleleResultEnvelope": "allele_validation",
            "AgmValidationResult": "agm_validation",
            "OntologyTermValidationResult": "ontology_term_validation", "ControlledVocabularyValidationResult": "controlled_vocabulary_validation",
            "DataProviderValidationResult": "data_provider_validation", "GOTermResultEnvelope": "gene_ontology_lookup",
            "GOAnnotationsResult": "go_annotations_lookup", "ReferenceValidationResult": "reference_validation",
            "OrthologsResult": "orthologs_lookup", "ChemicalValidationResult": "chemical_validation",
            "ExperimentalConditionValidationResult": "experimental_condition_validation",
            "RGDGOEvidencePolicyValidationResult": "rgd_go_evidence_policy_validation",
        }
        selected_inputs = {"query": input_text}
        if isinstance(input_text, str):
            try:
                structured = json.loads(input_text)
            except (ValueError, TypeError):
                structured = None
            if isinstance(structured, dict):
                selected_inputs = structured.get("selected_inputs", structured)
                if not isinstance(selected_inputs, dict):
                    raise ValueError("Standalone validator selected_inputs must be an object")
        requests = [DomainValidationRequest(
            request_id="standalone-" + uuid4().hex, validator_binding_id="standalone",
            validator_agent={"package_id": "agr.alliance", "agent_id": owners[result_schema.__name__]},
            target={"domain_pack_id": "agr.alliance"}, selected_inputs=selected_inputs, evidence=list(evidence),
        )]
    contracts = []
    for request in requests:
        if result_schema.__name__ == "RGDGOEvidencePolicyValidationResult":
            contract = policy_decision_contract(request, result_schema)
        elif result_schema.__name__ == "ExperimentalConditionValidationResult":
            contract = condition_decision_contract(request, result_schema,
                profile_mapped=request.request_id in profile_request_ids)
        else:
            contract = simple_decision_contract(
                request,
                result_schema,
                profile_mapped=request.request_id in profile_request_ids,
                authenticated_groups=authenticated_groups,
            )
        contracts.append(contract)
    runtime = CompactValidatorRuntime(contracts, capture_lookup)
    runtime.lookup_tool_names = LOOKUP_TOOLS
    if result_schema.__name__ == "RGDGOEvidencePolicyValidationResult":
        import sys
        policy = sys.modules[result_schema.__module__].EVIDENCE_POLICY
        for contract in contracts:
            records = [CanonicalValidatorRecord(
                candidate=ValidatorCandidate(value=code, label=basis,
                    details={"source_kind": "scientific_policy_option", "evidence_basis": basis, "eco_curie": eco}),
                values={},
            ) for basis, (code, eco) in policy.items()]
            seen = set()
            for text in _strings(contract.request.selected_inputs):
                for identifier in re.findall(r"\bRGD:[A-Za-z0-9][A-Za-z0-9_.-]*", text):
                    if identifier not in seen:
                        seen.add(identifier)
                        records.append(CanonicalValidatorRecord(
                            candidate=ValidatorCandidate(value=identifier, details={"source_kind": "supplied_unvalidated_identifier"}),
                            values={},
                        ))
            refs = runtime.workspace.record_sources(contract.request.request_id, source_id="supplied-policy-context", records=records)
            runtime.source_catalog.extend({"request_id": contract.request.request_id, "record_ref": reference,
                                           "value": record.candidate.value, "label": record.candidate.label,
                                           "source_kind": record.candidate.details["source_kind"]}
                                          for reference, record in zip(refs, records))
    return runtime


def capture_lookup(contract, tool_name, arguments, payload, *, request_scoped: bool = False):
    status = payload.get("lookup_status") or payload.get("status")
    outcomes = {"ok": "success", "success": "success", "not_found": "not_found",
                "ambiguous": "ambiguous", "conflict": "conflict", "blocked": "blocked",
                "error": "error", "transient": "error", "upstream_error": "error",
                "invalid_input": "blocked", "unsupported_identifier": "blocked"}

    def lookup_outcome(status):
        if status not in outcomes:
            raise ValueError(f"Unsupported lookup outcome from {tool_name}: {status}")
        return outcomes[status]

    outcome = lookup_outcome(status)
    method = arguments.get("method") or payload.get("method") or ("GET" if arguments.get("url") else tool_name)
    data = payload.get("data")
    items = data.get("items") if isinstance(data, dict) else None
    allele_groups = (isinstance(items, list) and method == "search_alleles_bulk"
                     and contract.result_schema.__name__ == "AlleleResultEnvelope")
    gene_groups = isinstance(items, list) and method == "search_genes_bulk"
    # A scoped request can own both a returned group and a blocked, input-capped symbol.
    capped_genes = gene_groups and bool((payload.get("coverage") or {}).get("input_cap_skipped"))
    # Partial allele retrieval can return authoritative rows along with a transient failure
    # (for example, fuzzy detail timeout or reference-count hydration failure).
    partial_alleles = (
        method in {"search_alleles", "get_alleles_by_reference", "get_allele_by_id", "get_allele_by_exact_symbol"}
        and bool(data)
        and (payload.get("coverage") or {}).get("source_failed")
    )
    has_records = outcome not in {"error", "blocked"} or allele_groups or partial_alleles or capped_genes
    entries = source_record_entries(tool_name, payload) if has_records else []
    count = payload.get("returned_count", len(entries))
    if type(count) is not int or count < len(entries):
        raise ValueError("Lookup returned_count must be a nonnegative count of returned records")
    # Normalize only the aggregate. A bulk display cap can hide every row of a successful input.
    if count == 0 and outcome == "success":
        outcome = "not_found"
    coverage: dict[str, Any] | None = deepcopy(payload.get("coverage"))
    if tool_name == "go_api_call":
        coverage = {key: deepcopy(payload[key]) for key in (
            "source_cursor", "source_limit", "returned_count", "next_source_cursor",
            "source_complete", "source_limit_capped", "source_response_truncated") if key in payload}
    message = payload.get("message")
    if isinstance(items, list):
        skipped = []
        if gene_groups:
            inputs = _bulk_gene_owned_inputs(contract.request)
            inputs.intersection_update(symbol.strip() for symbol in arguments["gene_symbols"])
        else:
            inputs = set(
                _strings(
                    non_context_request_inputs(
                        contract.request.selected_inputs,
                        input_selectors=contract.request.input_selectors,
                        target_input_values=contract.request.target.input_values,
                    )
                )
            )
        if allele_groups:
            # The provider trims symbols before partitioning the bulk inputs.
            inputs = {value.strip() for value in inputs}
        if allele_groups or gene_groups:
            skipped = scoped_input_cap_skips(coverage, inputs)
        matching = [index for index, item in enumerate(items) if item.get("input") in inputs]
        if not gene_groups and not matching and not skipped:
            raise ValueError("Bulk response has no input group belonging to this validator request")
        prefixes = tuple(f"/data/items/{index}/results/" for index in matching)
        entries = [(path, record) for path, record in entries if path.startswith(prefixes)]
        scoped_items = [items[index] for index in matching]
        count = len(entries)
        if allele_groups:
            outcome = outcomes[allele_bulk_lookup_status(scoped_items, inputs_skipped=bool(skipped))]
            coverage = {"items": [
                {"input": item["input"], "outcome": outcomes[item["lookup_status"]],
                 "coverage": deepcopy(item.get("coverage")), "returned_count": len(item["results"])}
                for item in scoped_items
            ]}
            message = scoped_items[0].get("message") if len(scoped_items) == 1 else None
            if skipped:
                coverage["input_cap_skipped"] = skipped
                note = f"The bulk input cap skipped {len(skipped)} input(s) for this request."
                message = f"{message} {note}" if message else note
        else:
            if gene_groups:
                outcome = lookup_outcome(gene_bulk_lookup_status(
                    scoped_items, total_results=count, skipped=skipped,
                    expected_inputs=None if request_scoped else inputs,
                ))
            item_coverage = scoped_bulk_coverage(scoped_items, skipped=skipped)
            if gene_groups or item_coverage is not None:
                coverage = item_coverage
    attempt = ValidatorLookupAttempt(provider=tool_name, method=method, query=deepcopy(arguments),
                                     result_count=count, outcome=outcome, coverage=coverage, message=message)
    schema = contract.result_schema
    component = schema.__name__ == "ExperimentalConditionValidationResult"
    if component:
        from src.lib.config.schema_discovery import discover_agent_schemas
        owner_schema = ("ControlledVocabularyValidationResult" if method in {"get_vocabulary_term", "search_vocabulary_terms"}
                        else "DataProviderValidationResult" if method in {"get_data_provider", "get_data_providers"}
                        else "OntologyTermValidationResult")
        schema = discover_agent_schemas()[owner_schema]
    role = None
    if schema.__name__ == "OrthologsResult":
        path = urlsplit(str(arguments.get("url", ""))).path.rstrip("/")
        if path.startswith("/api/gene/") and not path.endswith("/orthologs"):
            role = "query_gene"
    elif schema.__name__ == "AlleleResultEnvelope":
        from .compact_contracts import _is_allele_summary_attempt

        if not _is_allele_summary_attempt(attempt):
            role = "auxiliary_context"
    records = []
    for path, record in entries:
        canonical = canonical_record(record, schema, record_role=role)
        canonical = replace(canonical, source_path=path)
        if component:
            canonical = replace(canonical, result_rows={})
        records.append(canonical)
    return CapturedValidatorLookup(attempt=attempt, records=records)


def _bulk_gene_owned_inputs(request: DomainValidationRequest) -> set[str]:
    selection = select_gene_query(
        request.selected_inputs,
        input_selectors=request.input_selectors,
        target_input_values=request.target.input_values,
    )
    owned = {value for value in (selection.symbol or selection.gene_id, selection.proposed_symbol) if value}
    if owned:
        return owned
    if request.validator_binding_id == "standalone":
        non_context = non_context_request_inputs(
            request.selected_inputs,
            input_selectors=request.input_selectors,
            target_input_values=request.target.input_values,
        )
        return {stripped for value in _strings(non_context) if (stripped := value.strip())}
    return set()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
