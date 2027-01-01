"""Shared classification helpers for package-scoped validator results."""

from __future__ import annotations

from typing import Any, Literal, get_args

from src.lib.lookup_status import (
    LOOKUP_STATUS_AMBIGUOUS,
    LOOKUP_STATUS_BLOCKED,
    LOOKUP_STATUS_NOT_FOUND,
    LOOKUP_STATUS_SUCCESS,
    LOOKUP_STATUS_TRANSIENT,
)
from src.lib.domain_packs.value_presence import missing_resolved_value
from src.schemas.domain_validator import CandidateSearchSummary, DomainValidatorResultBase


LOOKUP_OUTCOME_TO_STATUS = {
    "success": LOOKUP_STATUS_SUCCESS,
    "not_found": LOOKUP_STATUS_NOT_FOUND,
    "ambiguous": LOOKUP_STATUS_AMBIGUOUS,
    "conflict": LOOKUP_STATUS_BLOCKED,
    "blocked": LOOKUP_STATUS_BLOCKED,
    "error": LOOKUP_STATUS_TRANSIENT,
}


def lookup_status_for_validator_outcome(
    outcome: Any,
    *,
    error_type: type[Exception] = ValueError,
) -> str:
    """Map validator lookup outcomes to the shared envelope lookup statuses."""

    try:
        return LOOKUP_OUTCOME_TO_STATUS[outcome]
    except KeyError as exc:
        raise error_type(f"Unrecognized lookup attempt outcome: {outcome!r}") from exc


ValidatorFailureClassification = Literal[
    "invalid_schema",
    "transient",
    "missing_expected_result_field",
    "ambiguous",
    "not_found",
    "conflict",
    "blocked",
    "rejected_candidates",
    "unresolved",
]
VALIDATOR_FAILURE_CLASSIFICATIONS: tuple[str, ...] = get_args(ValidatorFailureClassification)


def _lookup_attempts_complete_for_rejection(
    result: DomainValidatorResultBase,
    *,
    assessed_count: int,
) -> bool:
    """Return True only when no candidate-producing lookup attempt is
    capped/incomplete and assessed candidates cover all returned rows."""

    returned_total = 0
    for attempt in result.lookup_attempts:
        if attempt.outcome not in {"ambiguous", "success"}:
            continue
        returned_total += attempt.result_count
        coverage = attempt.coverage if isinstance(attempt.coverage, dict) else {}
        if (
            coverage.get("complete") is False
            or coverage.get("result_capped")
            or coverage.get("discovery_capped")
            or coverage.get("display_capped")
            or coverage.get("source_failed")
            or coverage.get("detail_missing_count")
            or coverage.get("input_cap_skipped")
        ):
            return False
    return assessed_count >= returned_total


def _classify_ambiguous_outcomes(
    result: DomainValidatorResultBase,
) -> Literal["ambiguous", "unresolved", "rejected_candidates", "not_found"]:
    """Classify an unresolved result whose lookup attempts include ``ambiguous``.

    Uses only structural candidate accounting (``CandidateSearchSummary`` or
    explicit ``scientific_assessment.disposition`` values) so a single
    unconfirmed candidate or all-excluded search does not read as "Several
    matches". Unassessed results without a search summary stay ``ambiguous``.
    """

    summary = getattr(result, "search_summary", None)
    if isinstance(summary, CandidateSearchSummary):
        if summary.retained_count >= 2:
            return "ambiguous"
        if summary.retained_count == 1:
            return "unresolved"
        if (
            summary.discovered_count == 0
            and summary.assessed_count == 0
            and not summary.search_incomplete
        ):
            return "not_found"
        if summary.assessed_count > 0 and not summary.search_incomplete:
            return "rejected_candidates"
        return "unresolved"

    assessed_count = 0
    retained_values: set[str] = set()
    for candidate in result.candidates:
        details = candidate.details if isinstance(candidate.details, dict) else {}
        assessment = details.get("scientific_assessment")
        if isinstance(assessment, dict):
            assessed_count += 1
            disposition = str(assessment.get("disposition") or "").strip().lower()
            if disposition == "excluded":
                continue
        value = str(candidate.value or "").strip()
        if value:
            retained_values.add(value)
    if assessed_count == 0:
        return "ambiguous"
    if len(retained_values) >= 2:
        return "ambiguous"
    if len(retained_values) == 1:
        return "unresolved"
    if _lookup_attempts_complete_for_rejection(result, assessed_count=assessed_count):
        return "rejected_candidates"
    return "unresolved"


def validator_failure_classification(
    result: DomainValidatorResultBase,
    *,
    error_type: type[Exception] = ValueError,
) -> ValidatorFailureClassification:
    """Classify unresolved validator results for validation finding details.

    Every value maps to a resolvable value's lookup outcome through
    ``resolvable_values.lookup_outcome_for_failure``. The order matters,
    because a decisive outcome (not_found, ambiguous, conflict,
    rejected_candidates, unresolved) overrules a value that reads as resolved:

    1. A lookup that could not run (an ``error`` or ``blocked`` outcome)
       makes the whole result non-decisive (transient, blocked): an outage
       never overrules a value, whatever the other lookups found.
    2. With no lookup, preserve the explicit unresolved scientific judgment.
       Missing resolved fields do not turn that judgment into a tool failure.
    3. A result that filled some expected fields but not others is
       incomplete (missing_expected_result_field). An unresolved result that
       filled none lists every expected field as missing whatever the
       reason, so that list alone does not decide.
    4. Otherwise what the lookups found decides: multiple retained/unassessed
       matches (ambiguous), a single retained or incomplete unconfirmed search
       (unresolved), a conflict, nothing anywhere (not_found), or lookups that
       found candidates the validator judged do not fit (rejected_candidates).
    """

    if getattr(result, "output_issues", []):
        return "missing_expected_result_field" if result.missing_expected_fields else "invalid_schema"
    methods = {attempt.method for attempt in result.lookup_attempts}
    if "invalid_schema" in methods:
        return "invalid_schema"
    if "validator_agent_error" in methods:
        return "transient"
    outcomes = {attempt.outcome for attempt in result.lookup_attempts}
    if "error" in outcomes:
        return "transient"
    if "blocked" in outcomes:
        return "blocked"
    if not outcomes:
        # Missing resolved fields are natural for an explicit unresolved judgment.
        # They do not imply a tool failed or that the validator failed to answer.
        return "unresolved"
    filled = any(not missing_resolved_value(value) for value in result.resolved_values.values())
    if result.missing_expected_fields and filled:
        # Some expected fields filled and others not: incomplete.
        return "missing_expected_result_field"
    if "ambiguous" in outcomes:
        return _classify_ambiguous_outcomes(result)
    if "conflict" in outcomes:
        return "conflict"
    if outcomes == {"not_found"}:
        return "not_found"
    if "success" in outcomes:
        summary = getattr(result, "search_summary", None)
        if isinstance(summary, CandidateSearchSummary):
            if summary.retained_count or summary.search_incomplete:
                # A successful ID lookup can leave plausible or unassessed records.
                return "unresolved"
            if summary.discovered_count == 0 and summary.assessed_count == 0:
                # Auxiliary lookups succeeded, but the complete target search found nothing to reject.
                return "not_found"
        # A lookup found something, and the validator judged no candidate fits.
        return "rejected_candidates"
    raise error_type(
        "Unable to classify unresolved validator result "
        f"{result.request_id!r} with lookup outcomes {sorted(outcomes)!r} "
        f"and methods {sorted(methods)!r}"
    )
