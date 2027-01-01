"""Alliance-owned lookup projection and detail-fetch helpers."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import logging
from typing import Any, Collection, Iterable, Mapping, Sequence

from agr_ai_curation_runtime.tool_result_bounds import env_positive_int

from agr_ai_curation_runtime.agr_lookup import (
    DEFAULT_BULK_TOTAL_MATCH_CAP,
    DETAIL_RETRY_STRATEGY_PER_CURIE,
    LOOKUP_STATUS_AMBIGUOUS,
    LOOKUP_STATUS_BLOCKED,
    LOOKUP_STATUS_NOT_FOUND,
    LOOKUP_STATUS_TRANSIENT,
    LookupProjectionMetadata,
    bulk_item_status_from_lookup_status as _runtime_bulk_item_status_from_lookup_status,
    candidate_from_result as _runtime_candidate_from_result,
    cap_bulk_total_matches,
    chunk_values,
    create_db_session,
    detail_fetch_failure,
    entity_detail_lookup_attempts as _runtime_entity_detail_lookup_attempts,
    lookup_attempt as _runtime_lookup_attempt,
    lookup_response_payload as _runtime_lookup_response_payload,
    projection_from_entity_match as _runtime_projection_from_entity_match,
    projection_from_result as _runtime_projection_from_result,
    structured_error_payload,
)

logger = logging.getLogger(__name__)

ALLIANCE_CURATION_DB_PROVIDER = "alliance_curation_db"
ALLIANCE_CURATION_TOOL_NAME = "agr_curation_query"
ALLIANCE_DETAIL_LOOKUP_STAGES = frozenset(
    {
        "batch_setup_gene_details",
        "batch_fetch_gene_details",
        "fetch_gene_details",
        "batch_setup_allele_details",
        "batch_fetch_allele_details",
        "fetch_allele_details",
    }
)
ALLIANCE_LOOKUP_PROVIDER_DATA_KEYS = (
    "curie",
    "id",
    "internal_id",
    "symbol",
    "name",
    "term_name",
    "vocabulary",
    "vocabulary_label",
    "taxon",
    "taxon_id",
    "gene_type",
    "match_type",
    "matched_variant",
    "ontology_type",
    "namespace",
    "abbreviation",
    "display_name",
    "definition",
    "obsolete",
    "synonyms",
)

_ONTOLOGY_METHODS = frozenset(
    {
        "get_ontology_term",
        "get_ontology_terms",
        "get_ontology_term_by_curie",
        "search_ontology_terms",
        "search_anatomy_terms",
        "search_life_stage_terms",
        "search_go_terms",
    }
)
_VOCABULARY_METHODS = frozenset(
    {
        "get_vocabulary_term",
        "map_curies_to_names",
        "search_vocabulary_terms",
    }
)
_ENTITY_METHODS = frozenset(
    {
        "map_entity_names_to_curies",
        "map_entity_curies_to_info",
    }
)


def alliance_projection_type(method: str) -> str:
    if "gene" in method:
        return "gene_reference"
    if "allele" in method:
        return "allele_reference"
    if method in _ONTOLOGY_METHODS:
        return "ontology_term_reference"
    if method in _VOCABULARY_METHODS:
        return "vocabulary_term_reference"
    if method in _ENTITY_METHODS:
        return "entity_reference"
    if "species" in method:
        return "species_reference"
    if "data_provider" in method:
        return "data_provider_reference"
    return "curation_db_reference"


def alliance_object_type(method: str) -> str | None:
    if "gene" in method:
        return "Gene"
    if "allele" in method:
        return "Allele"
    if method in _ONTOLOGY_METHODS:
        return "OntologyTerm"
    if method in _VOCABULARY_METHODS:
        return "VocabularyTerm"
    if method in _ENTITY_METHODS:
        return "Entity"
    if "species" in method:
        return "Species"
    if "data_provider" in method:
        return "DataProvider"
    return None


def alliance_projection_metadata(method: str) -> LookupProjectionMetadata:
    return LookupProjectionMetadata(
        provider=ALLIANCE_CURATION_DB_PROVIDER,
        tool_name=ALLIANCE_CURATION_TOOL_NAME,
        projection_type=alliance_projection_type(method),
        object_type=alliance_object_type(method),
        provider_data_keys=ALLIANCE_LOOKUP_PROVIDER_DATA_KEYS,
    )


def projection_from_result(
    method: str,
    result: Mapping[str, Any],
    *,
    projection_status: str = "resolved",
) -> dict[str, Any]:
    return _runtime_projection_from_result(
        method,
        result,
        projection_metadata=alliance_projection_metadata(method),
        projection_status=projection_status,
    )


def candidate_from_result(method: str, result: Mapping[str, Any]) -> dict[str, Any]:
    return _runtime_candidate_from_result(
        method,
        result,
        projection_metadata=alliance_projection_metadata(method),
    )


def projection_from_entity_match(
    method: str,
    result: Mapping[str, Any],
    *,
    taxon_id: str,
    projection_status: str = "resolved",
    matched_variant: str | None = None,
) -> dict[str, Any]:
    return _runtime_projection_from_entity_match(
        method,
        result,
        taxon_id=taxon_id,
        projection_metadata=alliance_projection_metadata(method),
        projection_status=projection_status,
        matched_variant=matched_variant,
    )


def lookup_attempt(
    *,
    method: str,
    attempted_query: Mapping[str, Any],
    lookup_status: str,
    explanation: str,
    candidate_count: int = 0,
    target_projection: Mapping[str, Any] | None = None,
    resolved: Mapping[str, Any] | None = None,
    error: BaseException | None = None,
) -> dict[str, Any]:
    return _runtime_lookup_attempt(
        method=method,
        attempted_query=attempted_query,
        lookup_status=lookup_status,
        explanation=explanation,
        candidate_count=candidate_count,
        projection_metadata=alliance_projection_metadata(method),
        target_projection=target_projection,
        resolved=resolved,
        error=error,
    )


def entity_detail_lookup_attempts(
    *,
    method: str,
    entity_kind: str,
    input_symbol: str,
    curie: str,
    taxon_id: str,
    matched_entity: str | None,
    match_type: str | None,
    detail_failures: Iterable[Mapping[str, Any]],
    data_provider: str | None = None,
) -> list[dict[str, Any]]:
    return _runtime_entity_detail_lookup_attempts(
        method=method,
        entity_kind=entity_kind,
        input_symbol=input_symbol,
        curie=curie,
        taxon_id=taxon_id,
        matched_entity=matched_entity,
        match_type=match_type,
        detail_failures=detail_failures,
        data_provider=data_provider,
        projection_metadata=alliance_projection_metadata(method),
    )


def lookup_response_payload(
    *,
    method: str,
    data: Any = None,
    count: int | None = None,
    warnings: list[str] | None = None,
    message: str | None = None,
    attempted_query: Mapping[str, Any] | None = None,
    exact_lookup: bool = False,
    attempts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return _runtime_lookup_response_payload(
        method=method,
        data=data,
        count=count,
        warnings=warnings,
        message=message,
        attempted_query=attempted_query,
        exact_lookup=exact_lookup,
        attempts=attempts,
        projection_metadata=alliance_projection_metadata(method),
    )


@dataclass(frozen=True)
class GeneQuerySelection:
    """Structural gene-query fields selected from non-context request inputs."""

    gene_id: str = ""
    symbol: str = ""
    mention: str = ""
    proposed_symbol: str = ""


def non_context_request_inputs(
    selected_inputs: Mapping[str, Any] | None,
    *,
    input_selectors: Mapping[str, Any] | None = None,
    target_input_values: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge request inputs while excluding fields declared ``context_only``."""
    merged: dict[str, Any] = {}
    if isinstance(target_input_values, Mapping):
        merged.update(target_input_values)
    if isinstance(selected_inputs, Mapping):
        merged.update(selected_inputs)
    if not isinstance(input_selectors, Mapping):
        return merged
    return {
        key: value
        for key, value in merged.items()
        if not (
            isinstance(input_selectors.get(key), Mapping)
            and input_selectors[key].get("context_only") is True
        )
    }


def _first_nonempty_str(values: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        raw = values.get(key)
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped:
                return stripped
    return ""


def select_gene_query(
    selected_inputs: Mapping[str, Any] | None,
    *,
    input_selectors: Mapping[str, Any] | None = None,
    target_input_values: Mapping[str, Any] | None = None,
) -> GeneQuerySelection:
    """Extract structural gene query inputs shared by prefetch and live capture."""
    inputs = non_context_request_inputs(
        selected_inputs,
        input_selectors=input_selectors,
        target_input_values=target_input_values,
    )
    return GeneQuerySelection(
        gene_id=_first_nonempty_str(inputs, ("proposed_gene_id", "gene_id")),
        symbol=_first_nonempty_str(inputs, ("mention", "gene_symbol", "proposed_symbol")),
        mention=_first_nonempty_str(inputs, ("mention",)),
        proposed_symbol=_first_nonempty_str(inputs, ("proposed_symbol",)),
    )


def scoped_input_cap_skips(coverage: Mapping[str, Any] | None, inputs: Collection[str]) -> list[str]:
    skipped = (coverage or {}).get("input_cap_skipped", [])
    if not isinstance(skipped, list) or not all(isinstance(value, str) for value in skipped):
        raise ValueError("Bulk input_cap_skipped must be a list of input strings")
    return [value for value in skipped if value in inputs]


def scoped_bulk_coverage(
    items: Sequence[Mapping[str, Any]], *, skipped: list[str],
) -> dict[str, Any] | None:
    """Describe only the returned groups and explicit omissions owned by this request."""
    coverage = None
    if len(items) == 1 and isinstance(items[0].get("coverage"), Mapping):
        coverage = deepcopy(dict(items[0]["coverage"]))
    elif items and all(isinstance(item.get("coverage"), Mapping) for item in items):
        coverage = {
            "items": [
                {
                    "input": item.get("input"),
                    "coverage": deepcopy(item["coverage"]),
                    "returned_count": len(item.get("results") or ()),
                }
                for item in items
            ],
            "complete": all(bool(item["coverage"].get("complete")) for item in items),
            "result_capped": any(bool(item["coverage"].get("result_capped")) for item in items),
        }
    if skipped:
        return {**(coverage or {}), "input_cap_skipped": skipped, "complete": False}
    return coverage


def gene_bulk_lookup_status(
    items: Sequence[Mapping[str, Any]], *, total_results: int, skipped: Collection[str],
    expected_inputs: Collection[str] | None,
) -> str:
    """Check each input before aggregating. Scoped seeds were checked against their plan."""
    if not items and not skipped:
        raise ValueError("Bulk response has no input group belonging to this validator request")
    if expected_inputs is not None:
        accounted_for = {item["input"] for item in items}.union(skipped)
        if not accounted_for.issuperset(expected_inputs):
            raise ValueError("Bulk gene response has a missing input group without an explicit cap skip")
    if len(items) == 1:
        status = items[0].get("lookup_status")
        if not isinstance(status, str) or not status.strip():
            raise ValueError("Bulk gene input lacks a lookup_status")
        if not skipped:
            return status.strip().lower()
    if total_results > 0 and not skipped:
        return "ok"
    statuses = {
        status.strip().lower()
        for item in items
        if isinstance((status := item.get("lookup_status")), str) and status.strip()
    }
    if skipped:
        statuses.add(LOOKUP_STATUS_BLOCKED)
    for candidate in (
        LOOKUP_STATUS_TRANSIENT,
        "error",
        "upstream_error",
        LOOKUP_STATUS_BLOCKED,
        "invalid_input",
        "unsupported_identifier",
        "conflict",
        LOOKUP_STATUS_AMBIGUOUS,
        "success",
        "ok",
    ):
        if candidate in statuses:
            return candidate
    return LOOKUP_STATUS_NOT_FOUND


# Candidate searches never establish a resolved identity. Order the aggregate
# outcomes by precedence so retained rows cannot hide an unavailable source.
ALLELE_SEARCH_ITEM_STATUS = {
    LOOKUP_STATUS_TRANSIENT: "transient_failure",
    LOOKUP_STATUS_BLOCKED: "blocked",
    LOOKUP_STATUS_AMBIGUOUS: "ambiguous",
    LOOKUP_STATUS_NOT_FOUND: "no_matches",
}


def allele_bulk_lookup_status(items: Iterable[Mapping[str, Any]], *, inputs_skipped: bool) -> str:
    """Reduce just the input groups owned by the batch or validator request."""
    statuses = {item["lookup_status"] for item in items}
    if inputs_skipped:
        statuses.add(LOOKUP_STATUS_BLOCKED)
    if not statuses or statuses.difference(ALLELE_SEARCH_ITEM_STATUS):
        raise ValueError(f"Unexpected allele search outcomes: {statuses!r}")
    return next(status for status in ALLELE_SEARCH_ITEM_STATUS if status in statuses)


def bulk_item_status_from_lookup_status(
    lookup_status: str,
    *,
    count: int,
    attempts: list[dict[str, Any]] | None = None,
) -> str:
    return _runtime_bulk_item_status_from_lookup_status(
        lookup_status,
        count=count,
        attempts=attempts,
        detail_lookup_stages=ALLIANCE_DETAIL_LOOKUP_STAGES,
    )


def _append_detail_failure(
    detail_failures: dict[str, list[dict[str, Any]]],
    curie: str,
    failure: dict[str, Any],
) -> None:
    detail_failures.setdefault(curie, []).append(failure)


def _append_batch_detail_failures(
    detail_failures: dict[str, list[dict[str, Any]]],
    curies: Iterable[str],
    *,
    lookup_stage: str,
    error: BaseException,
) -> None:
    for curie in curies:
        _append_detail_failure(
            detail_failures,
            curie,
            detail_fetch_failure(
                LOOKUP_STATUS_TRANSIENT,
                error=error,
                lookup_stage=lookup_stage,
                retry_strategy=DETAIL_RETRY_STRATEGY_PER_CURIE,
            ),
        )


def fetch_gene_details_bulk(
    db: Any,
    gene_curies: list[str],
    *,
    bulk_result_owns_reporting: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Fetch Alliance gene details and classify unresolved per-CURIE lookups."""
    unique_curies = list(dict.fromkeys(curie for curie in gene_curies if curie))
    if not unique_curies:
        return {}, {}

    detail_failures: dict[str, list[dict[str, Any]]] = {}
    warning_extra = {"sentry_skip_event": bulk_result_owns_reporting}
    try:
        from sqlalchemy import text

        session = create_db_session(db)
    except Exception as exc:
        logger.warning("Batch gene detail setup failed", extra=warning_extra)
        _append_batch_detail_failures(
            detail_failures,
            unique_curies,
            lookup_stage="batch_setup_gene_details",
            error=exc,
        )
        session = None
    if session is not None:
        try:
            details: dict[str, dict[str, Any]] = {}
            try:
                sql_query = text(
                    """
                SELECT
                    be.primaryexternalid,
                    symbol.displaytext as gene_symbol,
                    fullname.displaytext as gene_fullname,
                    taxon.curie as taxon_curie,
                    gt.name as gene_type_name
                FROM biologicalentity be
                JOIN gene g ON be.id = g.id
                LEFT JOIN ontologyterm taxon ON be.taxon_id = taxon.id
                LEFT JOIN ontologyterm gt ON g.genetype_id = gt.id
                LEFT JOIN slotannotation symbol ON g.id = symbol.singlegene_id
                    AND symbol.slotannotationtype = 'GeneSymbolSlotAnnotation'
                    AND symbol.obsolete = false
                LEFT JOIN slotannotation fullname ON g.id = fullname.singlegene_id
                    AND fullname.slotannotationtype = 'GeneFullNameSlotAnnotation'
                    AND fullname.obsolete = false
                WHERE be.primaryexternalid IN :gene_ids
                    AND be.obsolete = false
                    AND be.internal = false
                """
                )
                for chunk in chunk_values(unique_curies):
                    rows = session.execute(
                        sql_query,
                        {"gene_ids": tuple(chunk)},
                    ).fetchall()
                    for row in rows:
                        details[row[0]] = {
                            "curie": row[0],
                            "symbol": row[1],
                            "name": row[2],
                            "taxon": row[3],
                            "gene_type": row[4],
                        }
            finally:
                session.close()

            for curie in unique_curies:
                if curie not in details:
                    _append_detail_failure(
                        detail_failures,
                        curie,
                        detail_fetch_failure(LOOKUP_STATUS_NOT_FOUND),
                    )
            return details, detail_failures
        except Exception as exc:
            logger.warning(
                "Batch gene detail fetch failed. Retrying per CURIE.",
                extra=warning_extra,
            )
            _append_batch_detail_failures(
                detail_failures,
                unique_curies,
                lookup_stage="batch_fetch_gene_details",
                error=exc,
            )

    details: dict[str, dict[str, Any]] = {}
    for curie in unique_curies:
        try:
            gene = db.get_gene(curie)
        except Exception as exc:
            logger.warning("Failed to fetch gene details", extra=warning_extra)
            _append_detail_failure(
                detail_failures,
                curie,
                detail_fetch_failure(
                    LOOKUP_STATUS_TRANSIENT,
                    error=exc,
                    lookup_stage="fetch_gene_details",
                ),
            )
            continue
        if not gene:
            _append_detail_failure(
                detail_failures,
                curie,
                detail_fetch_failure(LOOKUP_STATUS_NOT_FOUND),
            )
            continue
        if getattr(gene, "obsolete", False) or getattr(gene, "internal", False):
            _append_detail_failure(
                detail_failures,
                curie,
                detail_fetch_failure(LOOKUP_STATUS_NOT_FOUND),
            )
            continue
        details[curie] = {
            "curie": getattr(gene, "primaryExternalId", curie),
            "symbol": (
                gene.geneSymbol.displayText
                if getattr(gene, "geneSymbol", None)
                else None
            ),
            "name": (
                gene.geneFullName.displayText
                if getattr(gene, "geneFullName", None)
                else None
            ),
            "taxon": getattr(gene, "taxon", None),
            "gene_type": (
                gene.geneType.get("name")
                if getattr(gene, "geneType", None) and isinstance(gene.geneType, dict)
                else str(gene.geneType) if getattr(gene, "geneType", None) else None
            ),
        }
    return details, detail_failures


def fetch_allele_details_bulk(
    db: Any,
    allele_curies: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Fetch bounded rich allele facts through the maintained client, not duplicate SQL."""
    unique_curies = list(dict.fromkeys(curie for curie in allele_curies if curie))
    details: dict[str, dict[str, Any]] = {}
    failures: dict[str, list[dict[str, Any]]] = {}
    for chunk in chunk_values(unique_curies):
        try:
            rows = db.get_allele_candidate_details(chunk)
            found = {row["curie"]: row for row in rows}
            details.update(found)
            for curie in chunk:
                if curie not in found:
                    _append_detail_failure(failures, curie, detail_fetch_failure(LOOKUP_STATUS_NOT_FOUND))
        except Exception as exc:
            error_info = structured_error_payload(exc)
            logger.warning(
                "Batch allele detail fetch failed (chunk_size=%d, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                len(chunk),
                error_info.get("type"),
                error_info.get("cause_type"),
                error_info.get("category"),
                error_info.get("sqlstate"),
            )
            _append_batch_detail_failures(failures, chunk, lookup_stage="batch_fetch_allele_details", error=exc)
    return details, failures


ALLELE_REFERENCE_COUNT_SQL_TEXT = """
WITH target_alleles AS (
    SELECT be.id,
           be.primaryexternalid AS curie
    FROM public.biologicalentity be
    WHERE be.primaryexternalid IN :allele_curies
      AND NOT be.obsolete
      AND NOT be.internal
    UNION
    SELECT be.id,
           be.curie AS curie
    FROM public.biologicalentity be
    WHERE be.curie IN :allele_curies
      AND NOT be.obsolete
      AND NOT be.internal
)
SELECT ta.curie,
       COUNT(DISTINCT ar.references_id) AS reference_count
FROM target_alleles ta
JOIN public.allele a ON a.id = ta.id
JOIN public.allele_reference ar ON ar.allele_id = a.id
JOIN public.reference r ON r.id = ar.references_id
WHERE NOT r.obsolete
  AND NOT r.internal
GROUP BY ta.curie
"""


ALLELE_MUTATION_DESCRIPTION_MAX_NOTES_ENV = "AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES"
ALLELE_MUTATION_DESCRIPTION_MAX_NOTES_DEFAULT = 3
ALLELE_MUTATION_DESCRIPTION_MAX_CHARS_ENV = "AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS"
ALLELE_MUTATION_DESCRIPTION_MAX_CHARS_DEFAULT = 1000


def allele_mutation_description_max_notes() -> int:
    """Maximum distinct public mutation_description notes joined per allele."""
    return env_positive_int(
        ALLELE_MUTATION_DESCRIPTION_MAX_NOTES_ENV,
        ALLELE_MUTATION_DESCRIPTION_MAX_NOTES_DEFAULT,
    )


def allele_mutation_description_max_chars() -> int:
    """Maximum characters retained in an allele's hydrated mutation_description text."""
    return env_positive_int(
        ALLELE_MUTATION_DESCRIPTION_MAX_CHARS_ENV,
        ALLELE_MUTATION_DESCRIPTION_MAX_CHARS_DEFAULT,
    )


ALLELE_MUTATION_DESCRIPTION_SQL_TEXT = """
WITH target_alleles AS (
    SELECT be.id,
           be.primaryexternalid AS curie
    FROM public.biologicalentity be
    WHERE be.primaryexternalid IN :allele_curies
      AND NOT be.obsolete
      AND NOT be.internal
    UNION
    SELECT be.id,
           be.curie AS curie
    FROM public.biologicalentity be
    WHERE be.curie IN :allele_curies
      AND NOT be.obsolete
      AND NOT be.internal
)
SELECT ta.curie,
       n.id AS note_id,
       n.freetext
FROM target_alleles ta
JOIN public.allele a ON a.id = ta.id
JOIN public.biologicalentity_note bn ON bn.submittedobject_id = a.id
JOIN public.note n ON n.id = bn.relatednotes_id
JOIN public.vocabularyterm nt ON nt.id = n.notetype_id
WHERE lower(nt.name) = 'mutation_description'
  AND NOT nt.obsolete
  AND NOT n.obsolete
  AND NOT n.internal
  AND NULLIF(btrim(n.freetext), '') IS NOT NULL
ORDER BY ta.curie ASC, n.id ASC
"""

ALLELE_FUNCTIONAL_IMPACT_CHECK_SQL_TEXT = """
SELECT vt.name
FROM public.vocabularyterm vt
WHERE NOT vt.obsolete
  AND lower(vt.name) = lower(:impact)
  AND EXISTS (
      SELECT 1
      FROM public.slotannotation_vocabularyterm sv
      WHERE sv.functionalimpacts_id = vt.id
  )
LIMIT 1
"""


def _format_mutation_description_notes(
    notes: Iterable[str],
    *,
    max_notes: int,
    max_chars: int,
) -> tuple[str | None, bool]:
    """Deduplicate, join, and bound public mutation_description notes."""
    unique_notes: list[str] = []
    seen: set[str] = set()
    for raw in notes:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique_notes.append(cleaned)
    if not unique_notes:
        return None, False
    truncated = len(unique_notes) > max_notes
    joined = "\n\n".join(unique_notes[:max_notes])
    if len(joined) > max_chars:
        truncated = True
        if max_chars > 3:
            joined = joined[: max_chars - 3].rstrip() + "..."
        else:
            joined = joined[:max_chars]
    return joined, truncated


def _mark_annotation_capped(row: dict[str, Any], field_name: str) -> None:
    capped = row.get("annotations_capped")
    if capped is None:
        row["annotations_capped"] = [field_name]
    elif isinstance(capped, list) and field_name not in capped:
        capped.append(field_name)


def _query_reference_counts_on_session(
    session: Any,
    curies: list[str],
) -> dict[str, int]:
    from sqlalchemy import bindparam, text

    counts_by_curie: dict[str, int] = {}
    sql_query = text(ALLELE_REFERENCE_COUNT_SQL_TEXT).bindparams(
        bindparam("allele_curies", expanding=True)
    )
    for chunk in chunk_values(curies):
        result_rows = session.execute(
            sql_query,
            {"allele_curies": list(chunk)},
        ).fetchall()
        for curie, ref_count in result_rows:
            if curie is not None and ref_count is not None:
                counts_by_curie[str(curie)] = int(ref_count)
    return counts_by_curie


def _query_mutation_descriptions_on_session(
    session: Any,
    curies: list[str],
) -> dict[str, list[str]]:
    from sqlalchemy import bindparam, text

    notes_by_curie: dict[str, list[str]] = {}
    sql_query = text(ALLELE_MUTATION_DESCRIPTION_SQL_TEXT).bindparams(
        bindparam("allele_curies", expanding=True)
    )
    for chunk in chunk_values(curies):
        result_rows = session.execute(
            sql_query,
            {"allele_curies": list(chunk)},
        ).fetchall()
        for row in result_rows:
            if not row or len(row) < 3 or row[0] is None or row[2] is None:
                continue
            notes_by_curie.setdefault(str(row[0]), []).append(str(row[2]))
    return notes_by_curie


def hydrate_allele_reference_counts(
    db: Any,
    rows: Iterable[dict[str, Any]],
    *,
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Attach curated active reference counts from public.allele_reference in batched SQL.

    Preserves any integer ``reference_count`` already supplied on a row. When the DB client
    does not expose a SQL session (for example, lightweight unit-test stubs), returns
    ``{"status": "skipped_no_session"}`` and leaves ``reference_count`` unset. When session
    setup or SQL execution fails, returns ``{"status": "error", "error": <sanitized_info>}``
    and leaves ``reference_count`` unset rather than fabricating 0, so callers can surface
    the operational failure cleanly.
    """
    row_list = [row for row in rows if isinstance(row, dict)]
    if not row_list:
        return {"status": "ok"}

    missing_curies = list(
        dict.fromkeys(
            str(row.get("curie")).strip()
            for row in row_list
            if isinstance(row.get("curie"), str)
            and row["curie"].strip()
            and (
                not isinstance(row.get("reference_count"), int)
                or isinstance(row.get("reference_count"), bool)
            )
        )
    )
    if not missing_curies:
        return {"status": "ok"}

    try:
        from sqlalchemy import text

        session = create_db_session(db)
    except Exception as exc:
        error_info = structured_error_payload(exc)
        logger.warning(
            "Allele reference-count session setup failed (count=%d, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            len(missing_curies),
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
            extra={"sentry_skip_event": True},
        )
        return {"status": "error", "error": error_info}
    if session is None:
        return {"status": "skipped_no_session"}

    try:
        session.execute(
            text("SELECT set_config('statement_timeout', :timeout, true)"),
            {"timeout": str(max(1, int(timeout_ms)))},
        )
        counts_by_curie = _query_reference_counts_on_session(session, missing_curies)
    except Exception as exc:
        error_info = structured_error_payload(exc)
        logger.warning(
            "Batch allele reference-count query failed (count=%d, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            len(missing_curies),
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
            extra={"sentry_skip_event": True},
        )
        return {"status": "error", "error": error_info}
    finally:
        session.close()

    queried_set = set(missing_curies)
    for row in row_list:
        curie = row.get("curie")
        if isinstance(curie, str) and curie.strip() in queried_set:
            row["reference_count"] = counts_by_curie.get(curie.strip(), 0)
    return {"status": "ok"}


def hydrate_allele_supplementary_facts(
    db: Any,
    rows: Iterable[dict[str, Any]],
    *,
    timeout_ms: int = 15000,
    max_notes: int | None = None,
    max_chars: int | None = None,
    check_functional_impact: str | None = None,
) -> dict[str, Any]:
    """Hydrate reference_count and mutation_description (and optional impact check) in one SQL session.

    Using one read-only session avoids extra connection checkouts while reporting
    reference-count, mutation-description, and functional-impact check failures independently
    without fabricating values.
    """
    row_list = [row for row in rows if isinstance(row, dict)]
    missing_ref_curies = list(
        dict.fromkeys(
            str(row.get("curie")).strip()
            for row in row_list
            if isinstance(row.get("curie"), str)
            and row["curie"].strip()
            and (
                not isinstance(row.get("reference_count"), int)
                or isinstance(row.get("reference_count"), bool)
            )
        )
    )
    missing_note_curies = list(
        dict.fromkeys(
            str(row.get("curie")).strip()
            for row in row_list
            if isinstance(row.get("curie"), str)
            and row["curie"].strip()
            and not (
                isinstance(row.get("mutation_description"), str)
                and row["mutation_description"].strip()
            )
        )
    )
    impact_to_check = (
        check_functional_impact.strip()
        if isinstance(check_functional_impact, str) and check_functional_impact.strip()
        else None
    )

    ref_status: dict[str, Any] = {"status": "ok"}
    note_status: dict[str, Any] = {"status": "ok"}
    impact_status: dict[str, Any] = {"status": "skipped"}

    if not missing_ref_curies and not missing_note_curies and not impact_to_check:
        return {
            "reference_count": ref_status,
            "mutation_description": note_status,
            "functional_impact_check": impact_status,
        }

    effective_max_notes = (
        max(1, int(max_notes)) if max_notes is not None else allele_mutation_description_max_notes()
    )
    effective_max_chars = (
        max(1, int(max_chars)) if max_chars is not None else allele_mutation_description_max_chars()
    )

    try:
        from sqlalchemy import text

        session = create_db_session(db)
    except Exception as exc:
        error_info = structured_error_payload(exc)
        logger.warning(
            "Allele supplementary hydration session setup failed (ref_count=%d, note_count=%d, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            len(missing_ref_curies),
            len(missing_note_curies),
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
            extra={"sentry_skip_event": True},
        )
        if missing_ref_curies:
            ref_status = {"status": "error", "error": error_info}
        if missing_note_curies:
            note_status = {"status": "error", "error": error_info}
        if impact_to_check:
            impact_status = {"status": "error", "error": error_info}
        return {
            "reference_count": ref_status,
            "mutation_description": note_status,
            "functional_impact_check": impact_status,
        }

    if session is None:
        return {
            "reference_count": {"status": "skipped_no_session"} if missing_ref_curies else ref_status,
            "mutation_description": {"status": "skipped_no_session"} if missing_note_curies else note_status,
            "functional_impact_check": (
                {"status": "skipped_no_session"} if impact_to_check else impact_status
            ),
        }

    timeout_str = str(max(1, int(timeout_ms)))

    def _set_timeout() -> None:
        session.execute(
            text("SELECT set_config('statement_timeout', :timeout, true)"),
            {"timeout": timeout_str},
        )

    def _recover_session_for_next_query() -> dict[str, Any] | None:
        """Reset aborted transaction and re-establish statement_timeout; return error info if recovery fails."""
        rollback = getattr(session, "rollback", None)
        if callable(rollback):
            try:
                rollback()
            except Exception as exc:
                err = structured_error_payload(exc)
                logger.warning(
                    "Allele hydration rollback failed (exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                    err.get("type"),
                    err.get("cause_type"),
                    err.get("category"),
                    err.get("sqlstate"),
                    extra={"sentry_skip_event": True},
                )
                return err
        try:
            _set_timeout()
        except Exception as exc:
            err = structured_error_payload(exc)
            logger.warning(
                "Allele hydration timeout restoration failed (exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                err.get("type"),
                err.get("cause_type"),
                err.get("category"),
                err.get("sqlstate"),
                extra={"sentry_skip_event": True},
            )
            return err
        return None

    counts_by_curie: dict[str, int] | None = None
    notes_by_curie: dict[str, list[str]] | None = None
    session_unusable_error: dict[str, Any] | None = None
    try:
        _set_timeout()
        if missing_ref_curies:
            try:
                counts_by_curie = _query_reference_counts_on_session(session, missing_ref_curies)
            except Exception as exc:
                error_info = structured_error_payload(exc)
                logger.warning(
                    "Batch allele reference-count query failed (count=%d, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                    len(missing_ref_curies),
                    error_info.get("type"),
                    error_info.get("cause_type"),
                    error_info.get("category"),
                    error_info.get("sqlstate"),
                    extra={"sentry_skip_event": True},
                )
                ref_status = {"status": "error", "error": error_info}
                if missing_note_curies or impact_to_check:
                    session_unusable_error = _recover_session_for_next_query()

        if missing_note_curies:
            if session_unusable_error is not None:
                note_status = {"status": "error", "error": session_unusable_error}
            else:
                try:
                    notes_by_curie = _query_mutation_descriptions_on_session(session, missing_note_curies)
                except Exception as exc:
                    error_info = structured_error_payload(exc)
                    logger.warning(
                        "Batch allele mutation-description query failed (count=%d, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                        len(missing_note_curies),
                        error_info.get("type"),
                        error_info.get("cause_type"),
                        error_info.get("category"),
                        error_info.get("sqlstate"),
                        extra={"sentry_skip_event": True},
                    )
                    note_status = {"status": "error", "error": error_info}
                    if impact_to_check:
                        session_unusable_error = _recover_session_for_next_query()

        if impact_to_check:
            if session_unusable_error is not None:
                impact_status = {"status": "error", "error": session_unusable_error}
            else:
                try:
                    found = session.execute(
                        text(ALLELE_FUNCTIONAL_IMPACT_CHECK_SQL_TEXT),
                        {"impact": impact_to_check},
                    ).fetchall()
                    impact_status = {"status": "valid" if found else "invalid"}
                except Exception as exc:
                    error_info = structured_error_payload(exc)
                    logger.warning(
                        "Allele functional-impact vocabulary check failed (exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                        error_info.get("type"),
                        error_info.get("cause_type"),
                        error_info.get("category"),
                        error_info.get("sqlstate"),
                        extra={"sentry_skip_event": True},
                    )
                    impact_status = {"status": "error", "error": error_info}
    except Exception as exc:
        error_info = structured_error_payload(exc)
        logger.warning(
            "Allele supplementary hydration failed (exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
            extra={"sentry_skip_event": True},
        )
        if missing_ref_curies and counts_by_curie is None:
            ref_status = {"status": "error", "error": error_info}
        if missing_note_curies and notes_by_curie is None:
            note_status = {"status": "error", "error": error_info}
        if impact_to_check and impact_status.get("status") == "skipped":
            impact_status = {"status": "error", "error": error_info}
    finally:
        session.close()

    if counts_by_curie is not None:
        queried_refs = set(missing_ref_curies)
        for row in row_list:
            curie = row.get("curie")
            if isinstance(curie, str) and curie.strip() in queried_refs:
                row["reference_count"] = counts_by_curie.get(curie.strip(), 0)

    if notes_by_curie is not None:
        queried_notes = set(missing_note_curies)
        for row in row_list:
            curie = row.get("curie")
            if isinstance(curie, str) and curie.strip() in queried_notes:
                formatted, truncated = _format_mutation_description_notes(
                    notes_by_curie.get(curie.strip(), ()),
                    max_notes=effective_max_notes,
                    max_chars=effective_max_chars,
                )
                if formatted is not None:
                    row["mutation_description"] = formatted
                    if truncated:
                        _mark_annotation_capped(row, "mutation_description")

    return {
        "reference_count": ref_status,
        "mutation_description": note_status,
        "functional_impact_check": impact_status,
    }


__all__ = [
    "ALLIANCE_CURATION_DB_PROVIDER", "ALLIANCE_CURATION_TOOL_NAME", "ALLIANCE_DETAIL_LOOKUP_STAGES",
    "ALLELE_FUNCTIONAL_IMPACT_CHECK_SQL_TEXT",
    "ALLELE_MUTATION_DESCRIPTION_MAX_CHARS_DEFAULT", "ALLELE_MUTATION_DESCRIPTION_MAX_CHARS_ENV",
    "ALLELE_MUTATION_DESCRIPTION_MAX_NOTES_DEFAULT", "ALLELE_MUTATION_DESCRIPTION_MAX_NOTES_ENV",
    "ALLELE_MUTATION_DESCRIPTION_SQL_TEXT", "ALLELE_REFERENCE_COUNT_SQL_TEXT",
    "DEFAULT_BULK_TOTAL_MATCH_CAP", "GeneQuerySelection", "allele_mutation_description_max_chars",
    "allele_mutation_description_max_notes", "alliance_object_type", "alliance_projection_metadata",
    "alliance_projection_type", "bulk_item_status_from_lookup_status", "candidate_from_result",
    "cap_bulk_total_matches", "entity_detail_lookup_attempts", "fetch_allele_details_bulk",
    "fetch_gene_details_bulk", "hydrate_allele_reference_counts",
    "hydrate_allele_supplementary_facts", "lookup_attempt", "lookup_response_payload",
    "non_context_request_inputs", "projection_from_entity_match", "projection_from_result",
    "select_gene_query",
]
