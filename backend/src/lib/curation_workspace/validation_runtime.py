"""Shared validation helpers for pipeline and workspace mutation flows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.schemas.curation_workspace import (
    CurationValidationCounts,
    DomainEnvelopeValidationFindingProjection,
    DomainEnvelopeValidationStatus,
    DomainEnvelopeValidationSummaryProjection,
    FieldValidationStatus,
    FieldValidationResult,
    ValidationCandidateMatch,
)
from src.schemas.domain_envelope import DomainEnvelope


_FIELD_STATUS_RANK: dict[FieldValidationStatus, int] = {
    FieldValidationStatus.VALIDATED: 0,
    FieldValidationStatus.SKIPPED: 0,
    FieldValidationStatus.OVERRIDDEN: 1,
    FieldValidationStatus.NOT_FOUND: 2,
    FieldValidationStatus.AMBIGUOUS: 3,
    FieldValidationStatus.INVALID_FORMAT: 4,
    FieldValidationStatus.CONFLICT: 5,
    FieldValidationStatus.UNRESOLVED: 5,
}


def dedupe(values: Sequence[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        deduped.append(value)
        seen.add(value)
    return deduped


def field_validation_status(value: Any) -> tuple[FieldValidationStatus, list[str]]:
    if value is None:
        return (
            FieldValidationStatus.INVALID_FORMAT,
            ["Extracted field is empty and needs curator review."],
        )
    if isinstance(value, str) and not value.strip():
        return (
            FieldValidationStatus.INVALID_FORMAT,
            ["Extracted field is blank and needs curator review."],
        )
    if isinstance(value, (list, dict)) and not value:
        return (
            FieldValidationStatus.INVALID_FORMAT,
            ["Extracted field is empty and needs curator review."],
        )
    return (FieldValidationStatus.SKIPPED, [])


def domain_envelope_field_validation_results(
    envelope: DomainEnvelope,
    *,
    envelope_revision: int,
    object_id: str,
    field_keys: Sequence[str],
    field_aliases_by_key: Mapping[str, Sequence[str]] | None = None,
    resolver: str = "domain_envelope_validation_findings",
) -> tuple[dict[str, FieldValidationResult], list[str]]:
    """Map envelope validation findings into curator-facing field results."""

    from src.lib.domain_packs.materialization import project_validation_summary_projections

    current_envelope = envelope.model_copy(update={"validation_findings": [
        finding for finding in envelope.validation_findings
        if finding.details.get("machine_review") != "pending"
    ]})
    summaries = project_validation_summary_projections(
        current_envelope,
        envelope_revision=envelope_revision,
    )
    object_summaries = [
        summary
        for summary in summaries
        if summary.object_id == object_id and summary.field_path is None
    ]
    field_summaries_by_path: dict[str, list[DomainEnvelopeValidationSummaryProjection]] = {}
    for summary in summaries:
        if summary.object_id is None:
            continue
        if summary.object_id == object_id and summary.field_path is not None:
            field_summaries_by_path.setdefault(summary.field_path, []).append(summary)

    results: dict[str, FieldValidationResult] = {}
    all_warnings: list[str] = []
    for field_key in field_keys:
        field_paths = _field_validation_lookup_paths(
            field_key,
            field_aliases_by_key=field_aliases_by_key,
        )
        relevant_summaries = [
            *(
                summary
                for field_path in field_paths
                for summary in field_summaries_by_path.get(field_path, [])
            ),
            *object_summaries,
        ]
        if relevant_summaries:
            result = _field_result_from_validation_summaries(
                relevant_summaries,
                resolver=resolver,
            )
            results[field_key] = result
            all_warnings.extend(result.warnings)
            continue

        warnings = [
            (
                "No envelope validation findings targeted this field; "
                "validation status was not inferred from the populated draft value."
            )
        ]
        results[field_key] = FieldValidationResult(
            status=FieldValidationStatus.SKIPPED,
            resolver=resolver,
            warnings=warnings,
        )
        all_warnings.extend(warnings)

    return results, dedupe(all_warnings)


def field_validation_aliases(
    field_key: str,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return envelope paths that should share one curator field validation state."""

    aliases: list[str] = []

    def add(raw_path: Any) -> None:
        if not isinstance(raw_path, str):
            return
        path = raw_path.strip()
        if not path or path in aliases:
            return
        aliases.append(path)
        parent_path = _parent_selector_field_path(path)
        if parent_path is not None and parent_path not in aliases:
            aliases.append(parent_path)

    add(field_key)

    metadata_value = metadata if isinstance(metadata, Mapping) else {}
    add(metadata_value.get("source_field_path"))

    materializes_to = metadata_value.get("materializes_to_field_paths")
    if isinstance(materializes_to, Sequence) and not isinstance(materializes_to, str):
        for raw_path in materializes_to:
            add(raw_path)

    return tuple(aliases)


def increment_validation_count(
    counts: CurationValidationCounts,
    status: FieldValidationStatus,
) -> None:
    if status == FieldValidationStatus.VALIDATED:
        counts.validated += 1
    elif status == FieldValidationStatus.AMBIGUOUS:
        counts.ambiguous += 1
    elif status == FieldValidationStatus.NOT_FOUND:
        counts.not_found += 1
    elif status == FieldValidationStatus.INVALID_FORMAT:
        counts.invalid_format += 1
    elif status == FieldValidationStatus.CONFLICT:
        counts.conflict += 1
    elif status == FieldValidationStatus.UNRESOLVED:
        counts.unresolved += 1
    elif status == FieldValidationStatus.SKIPPED:
        counts.skipped += 1
    elif status == FieldValidationStatus.OVERRIDDEN:
        counts.overridden += 1


def _field_result_from_validation_summaries(
    summaries: Sequence[DomainEnvelopeValidationSummaryProjection],
    *,
    resolver: str,
) -> FieldValidationResult:
    finding_projections = [
        finding
        for summary in summaries
        for finding in summary.findings
    ]
    status = _highest_field_status(
        _field_status_for_finding(finding) for finding in finding_projections
    )
    warnings = [
        finding.message
        for finding in finding_projections
        if _field_status_for_finding(finding) is not FieldValidationStatus.VALIDATED
    ]
    return FieldValidationResult(
        status=status,
        resolver=resolver,
        candidate_searches={
            result["request_id"]: result["search_summary"]
            for finding in finding_projections
            if isinstance(result := finding.details.get("validation_result"), Mapping)
            and result.get("search_summary") is not None
        },
        candidate_matches=_candidate_matches_for_findings(finding_projections),
        warnings=dedupe(warnings),
    )


def _field_validation_lookup_paths(
    field_key: str,
    *,
    field_aliases_by_key: Mapping[str, Sequence[str]] | None,
) -> tuple[str, ...]:
    if field_aliases_by_key is None:
        return field_validation_aliases(field_key)

    aliases = field_aliases_by_key.get(field_key)
    if aliases is None:
        return field_validation_aliases(field_key)

    paths: list[str] = []
    for alias in aliases:
        if not isinstance(alias, str):
            continue
        path = alias.strip()
        if path and path not in paths:
            paths.append(path)
    if field_key not in paths:
        paths.insert(0, field_key)
    return tuple(paths)


def _parent_selector_field_path(path: str) -> str | None:
    for suffix in (".curie", ".name"):
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return None


def _field_status_for_finding(
    finding: DomainEnvelopeValidationFindingProjection,
) -> FieldValidationStatus:
    if finding.summary_status is DomainEnvelopeValidationStatus.RESOLVED:
        return FieldValidationStatus.VALIDATED
    if finding.summary_status is DomainEnvelopeValidationStatus.WAIVED:
        return FieldValidationStatus.OVERRIDDEN

    from src.lib.validation_history.assessments import FINDING_CODE
    if finding.code == FINDING_CODE:
        return FieldValidationStatus.UNRESOLVED
    code = (finding.code or "").lower()
    details = dict(finding.details)
    lookup_status = _lookup_status_from_details(details)
    failure_classification = _optional_string(details.get("failure_classification"))

    if failure_classification == "not_found":
        return FieldValidationStatus.NOT_FOUND
    if failure_classification == "ambiguous":
        return FieldValidationStatus.AMBIGUOUS
    if failure_classification in {"rejected_candidates", "unresolved"}:
        return FieldValidationStatus.UNRESOLVED
    if failure_classification in {
        "transient",
        "blocked",
        "under_development",
        "conflict",
        "missing_expected_result_field",
    }:
        return FieldValidationStatus.CONFLICT

    if lookup_status == "not_found":
        return FieldValidationStatus.NOT_FOUND
    if lookup_status == "ambiguous":
        return FieldValidationStatus.AMBIGUOUS
    if lookup_status in {"transient", "blocked", "under_development"}:
        return FieldValidationStatus.CONFLICT
    if lookup_status == "success":
        result = details.get("validation_result")
        if (
            code == "domain_pack.validator_unresolved"
            or failure_classification is not None
            or (isinstance(result, Mapping) and result.get("status") == "unresolved")
        ):
            return FieldValidationStatus.UNRESOLVED
        return FieldValidationStatus.VALIDATED
    if (
        "invalid_format" in code
        or "curie_prefix" in code
        or "invalid_curie" in code
        or "prefix_mismatch" in code
    ):
        return FieldValidationStatus.INVALID_FORMAT
    if finding.summary_status in {
        DomainEnvelopeValidationStatus.PLANNED,
        DomainEnvelopeValidationStatus.BLOCKED,
        DomainEnvelopeValidationStatus.UNRESOLVED,
    }:
        return FieldValidationStatus.CONFLICT
    return FieldValidationStatus.CONFLICT


def _highest_field_status(
    statuses: Sequence[FieldValidationStatus] | Any,
) -> FieldValidationStatus:
    status_list = list(statuses)
    if not status_list:
        return FieldValidationStatus.SKIPPED
    return max(status_list, key=lambda status: _FIELD_STATUS_RANK[status])


def _lookup_status_from_details(details: Mapping[str, Any]) -> str | None:
    lookup_status = _optional_string(details.get("lookup_status"))
    if lookup_status is not None:
        return lookup_status
    lookup_attempts = details.get("lookup_attempts")
    if isinstance(lookup_attempts, list):
        statuses = [
            _optional_string(attempt.get("lookup_status"))
            for attempt in lookup_attempts
            if isinstance(attempt, Mapping)
        ]
        for status in ("blocked", "under_development", "transient", "ambiguous", "not_found", "success"):
            if status in statuses:
                return status
    return None


def _candidate_matches_for_findings(
    findings: Sequence[DomainEnvelopeValidationFindingProjection],
) -> list[ValidationCandidateMatch]:
    matches: list[ValidationCandidateMatch] = []
    seen: dict[tuple[str | None, str | None], list[dict[str, Any] | None]] = {}
    for finding in findings:
        raw_matches = finding.details.get("candidate_matches")
        if not isinstance(raw_matches, list):
            continue
        for raw_match in raw_matches:
            if not isinstance(raw_match, Mapping):
                continue
            match = _candidate_match_from_mapping(raw_match)
            key = (match.identifier, match.label)
            assessments = seen.setdefault(key, [])
            if match.scientific_assessment in assessments:
                continue
            assessments.append(match.scientific_assessment)
            matches.append(match)
    return matches


def _candidate_match_from_mapping(
    raw_match: Mapping[str, Any],
) -> ValidationCandidateMatch:
    """A validator candidate (``ValidatorCandidate``: value, label, score) as a match.

    Each part reads its own key; a missing label stays missing (ALL-1283).
    """

    score = raw_match.get("score")
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        score = None
    details = raw_match.get("details")
    return ValidationCandidateMatch(
        scientific_assessment=details.get("scientific_assessment") if isinstance(details, Mapping) else None,
        label=_optional_string(raw_match.get("label")),
        identifier=_optional_string(raw_match.get("value")),
        score=score,
    )


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


__all__ = [
    "dedupe",
    "domain_envelope_field_validation_results",
    "field_validation_status",
    "field_validation_aliases",
    "increment_validation_count",
]
