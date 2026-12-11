"""Deterministic validator input selector resolution."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Mapping, Sequence

from pydantic import ValidationError

from src.lib.domain_packs.evidence_scope import (
    EvidenceRecordView,
    binding_evidence,
    evidence_record_field_paths,
    evidence_record_id,
    reads_record_evidence,
    selector_field_path,
)
from src.lib.domain_packs.resolvable_values import OVERRULED_KEY_PREFIX, without_overruled
from src.lib.domain_packs.validation_registry import ValidatorBindingMatch
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    FieldRef,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    parse_field_path,
)
from src.schemas.domain_pack_metadata import DomainPackInputSelector
from src.schemas.domain_validator import (
    DomainValidationRequest,
    ValidationTarget,
    ValidatorAgentRef,
)


@dataclass(frozen=True)
class SelectorBuildResult:
    """Result of resolving selectors for one validator binding match."""

    request: DomainValidationRequest | None
    findings: tuple[ValidationFinding, ...]
    selected_inputs: dict[str, Any]
    input_selectors: dict[str, dict[str, Any]]
    evidence: list[dict[str, Any]]
    # Verified all-optional scientific absence, never a configuration/selector failure.
    absent_inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class _SelectorProblem:
    code: str
    input_name: str
    message: str
    selector: DomainPackInputSelector
    details: dict[str, Any]
    field_path: str | None = None


_OPTIONAL_INPUT_MISSING = object()


def build_domain_validation_request(
    match: ValidatorBindingMatch,
) -> SelectorBuildResult:
    """Build a validator request or structured selector findings for one match."""

    binding = match.binding
    if binding.unrouted:
        # No route means no validator to run; the target stays unresolved.
        problem = _route_problem(match)
        return SelectorBuildResult(
            request=None,
            findings=(_problem_finding(match, problem),),
            selected_inputs={},
            input_selectors={"route_by": _selector_payload(problem.selector)},
            evidence=_evidence_records_for_target(match),
        )
    problems: list[_SelectorProblem] = []
    selected_inputs: dict[str, Any] = {}
    selectors: dict[str, dict[str, Any]] = {}
    declared_non_literal_inputs = False
    selected_non_literal_inputs = False
    missing_optional_non_literal_inputs: list[str] = []

    for input_name, selector in binding.input_fields.items():
        selectors[input_name] = _selector_payload(selector)
        counts_as_non_literal = not _is_literal_like(selector) and not selector.context_only
        if counts_as_non_literal:
            declared_non_literal_inputs = True
        value, problem = _resolve_selector(match, input_name, selector)
        if problem is not None:
            problems.append(problem)
            continue
        if value is _OPTIONAL_INPUT_MISSING:
            if counts_as_non_literal:
                missing_optional_non_literal_inputs.append(input_name)
            continue
        if counts_as_non_literal:
            selected_non_literal_inputs = True
        selected_inputs[input_name] = value

    if problems:
        return SelectorBuildResult(
            request=None,
            findings=tuple(_problem_finding(match, problem) for problem in problems),
            selected_inputs=selected_inputs,
            input_selectors=selectors,
            evidence=_evidence_records_for_target(match),
        )

    if (
        declared_non_literal_inputs
        and missing_optional_non_literal_inputs
        and not selected_non_literal_inputs
    ):
        return SelectorBuildResult(
            request=None,
            findings=(),
            selected_inputs=selected_inputs,
            input_selectors=selectors,
            evidence=_evidence_records_for_target(match),
            absent_inputs=(tuple(missing_optional_non_literal_inputs)
                           if binding.validator_agent is not None else ()),
        )

    if binding.validator_agent is None:
        return SelectorBuildResult(
            request=None,
            findings=(),
            selected_inputs=selected_inputs,
            input_selectors=selectors,
            evidence=_evidence_records_for_target(match),
        )

    expected_result_fields = _element_expected_result_fields(
        match, binding.expected_result_fields
    )
    optional_result_fields = (
        _element_expected_result_fields(match, binding.optional_result_fields)
        if binding.optional_result_fields
        else None
    )
    target = _validation_target(match, selected_inputs)
    validation_guidance = (
        match.object_envelope.validation_guidance
        if match.object_envelope is not None
        else None
    )
    request_payload = {
        "validator_binding_id": binding.binding_id,
        "validator_agent": binding.validator_agent.to_dict(),
        "target": target.model_dump(mode="json", exclude_none=True),
        "selected_inputs": selected_inputs,
        "expected_result_fields": expected_result_fields,
    }
    if optional_result_fields is not None:
        request_payload["optional_result_fields"] = optional_result_fields
    if validation_guidance is not None:
        request_payload["validation_guidance"] = validation_guidance
    request_id = (
        "domain-validation:"
        + sha256(
            json.dumps(request_payload, sort_keys=True).encode("utf-8")
        ).hexdigest()
    )

    return SelectorBuildResult(
        request=DomainValidationRequest(
            validation_guidance=validation_guidance,
            request_id=request_id,
            validator_binding_id=binding.binding_id,
            validator_agent=ValidatorAgentRef.model_validate(
                binding.validator_agent.to_dict()
            ),
            target=target,
            selected_inputs=selected_inputs,
            input_selectors=selectors,
            evidence=_evidence_records_for_target(match),
            expected_result_fields=expected_result_fields,
            optional_result_fields=optional_result_fields,
        ),
        findings=(),
        selected_inputs=selected_inputs,
        input_selectors=selectors,
        evidence=_evidence_records_for_target(match),
    )


def _selector_payload(selector: DomainPackInputSelector) -> dict[str, Any]:
    return selector.model_dump(mode="json", exclude_none=True)


def _element_indexed_path(match: ValidatorBindingMatch, declared_path: str) -> str:
    """Resolve a declared bare path to its indexed element for a fanned-out match.

    For a multivalued-element match a declared path that references the multivalued base
    field — OR a sibling path that shares an outer multivalued prefix of the base — is
    rewritten to point at the element the engine is validating: each shared multivalued
    segment carries the index the engine chose for that level (``field[i]`` for a single-
    level field, ``a[i].b[j]`` for a nested one, ``a[i].sibling`` for a sibling under the
    same outer list). Any path that shares no multivalued-boundary prefix with the base —
    and every scalar/legacy match (no element index) — is returned unchanged, so non-
    multivalued behavior is identical. Delegates to the match so the boundary→index mapping
    lives where the fan-out was computed.
    """

    return match.resolve_input_path(declared_path)


def _element_expected_result_fields(
    match: ValidatorBindingMatch,
    expected_result_fields: Mapping[str, Any],
) -> dict[str, Any]:
    """Retarget ``expected_result_fields`` write-back paths to the matched element.

    Each value that names the multivalued base field is rewritten to ``field[i]`` so a
    resolved value materializes onto the element the engine validated. Values that name
    other fields are unchanged; for scalar/legacy matches the mapping is returned as-is.
    """

    if match.field_definition is None or (
        match.element_index is None and match.resolved_field_path is None
    ):
        return dict(expected_result_fields)
    return {
        result_field: (
            _element_indexed_path(match, raw_path)
            if isinstance(raw_path, str)
            else raw_path
        )
        for result_field, raw_path in expected_result_fields.items()
    }


# Sources that produce a fixed/derived value rather than reading the validation
# target's identity. They never gate the "no target field selected -> skip" decision.
_LITERAL_LIKE_SOURCES = frozenset({"literal", "payload_keyed_literal"})


def _is_literal_like(selector: DomainPackInputSelector) -> bool:
    return selector.source in _LITERAL_LIKE_SOURCES


def binding_literal_inputs(match: ValidatorBindingMatch) -> dict[str, Any] | None:
    """Resolve only catalogue scope. An unmapped selector cannot authorize a wider list."""
    scope = {}
    for name, selector in match.binding.input_fields.items():
        if _is_literal_like(selector):
            value, problem = _resolve_selector(match, name, selector)
            if problem or value is _OPTIONAL_INPUT_MISSING:
                return None
            scope[name] = value
    return scope


def _resolve_selector(
    match: ValidatorBindingMatch,
    input_name: str,
    selector: DomainPackInputSelector,
) -> tuple[Any, _SelectorProblem | None]:
    if selector.source == "literal":
        return selector.value, None

    if selector.source == "payload_keyed_literal":
        return _resolve_payload_keyed_literal(match, input_name, selector)

    if selector.source == "payload":
        if match.object_envelope is None:
            return _missing(
                input_name, selector, "payload selectors require an object target"
            )
        resolved_path = _element_indexed_path(match, selector.path or "")
        value, exists = _value_at_path(
            match.object_envelope.payload, resolved_path
        )
        if not exists or _names_overruled_identity(resolved_path):
            return _missing_field(
                input_name,
                selector,
                f"Payload path '{resolved_path}' is missing from the target object.",
                field_path=resolved_path,
            )
        # An identity a validator overruled is never a validator input.
        return _single_value(
            input_name, selector, without_overruled(value), field_path=resolved_path
        )

    if selector.source == "object_metadata":
        if match.object_envelope is None:
            return _missing(
                input_name,
                selector,
                "object_metadata selectors require an object target",
            )
        value, exists = _value_at_path(
            match.object_envelope.metadata, selector.path or ""
        )
        if not exists:
            return _missing_field(
                input_name,
                selector,
                f"Object metadata path '{selector.path}' is missing from the target object.",
            )
        return _single_value(input_name, selector, value)

    if selector.source == "envelope_metadata":
        value, exists = _value_at_path(match.envelope.metadata, selector.path or "")
        if not exists:
            return _missing_field(
                input_name,
                selector,
                f"Envelope metadata path '{selector.path}' is missing.",
            )
        return _single_value(input_name, selector, value)

    if selector.source == "evidence_record":
        return _resolve_evidence_record_selector(match, input_name, selector)

    if selector.source == "object_ref":
        return _resolve_object_ref_selector(match, input_name, selector)

    return _missing(
        input_name, selector, f"Unsupported selector source '{selector.source}'"
    )


def _resolve_payload_keyed_literal(
    match: ValidatorBindingMatch,
    input_name: str,
    selector: DomainPackInputSelector,
) -> tuple[Any, _SelectorProblem | None]:
    """Map a sibling payload value through ``key_map`` to a fixed literal input.

    Generic mechanism for an input (e.g. a CV ``subset``) whose value depends on
    another staged field on the same object. The sibling value is read from the
    object payload at ``selector.path``, normalized to a case-insensitive string
    key, and mapped through ``selector.key_map``. A key with no mapping resolves to
    the optional-missing sentinel (the input is simply omitted) so that an
    unrecognized sibling value never invents an unintended literal.
    """

    if match.object_envelope is None:
        return _missing(
            input_name,
            selector,
            "payload_keyed_literal selectors require an object target",
        )
    key_value, exists = _value_at_path(
        match.object_envelope.payload, selector.path or ""
    )
    if not exists or key_value is None:
        return _OPTIONAL_INPUT_MISSING, None
    key = str(key_value).strip().lower()
    key_map = selector.key_map or {}
    mapped = None
    for raw_key, mapped_value in key_map.items():
        if str(raw_key).strip().lower() == key:
            mapped = mapped_value
            break
    if mapped is None:
        # Unknown sibling value -> omit the keyed input rather than guess a literal.
        return _OPTIONAL_INPUT_MISSING, None
    return mapped, None


def _resolve_evidence_record_selector(
    match: ValidatorBindingMatch,
    input_name: str,
    selector: DomainPackInputSelector,
) -> tuple[Any, _SelectorProblem | None]:
    if match.object_envelope is None:
        return _missing(
            input_name, selector, "evidence_record selectors require an object target"
        )

    records = _projected_evidence_records(
        match.envelope, match.object_envelope, whole_record=selector.field_path is None
    )
    if selector.record_id is not None:
        records = tuple(
            view for view in records if evidence_record_id(view.record) == selector.record_id
        )
    resolved_field_path = None
    if selector.field_path is not None:
        resolved_field_path = _element_indexed_path(match, selector.field_path)
        records = tuple(
            view for view in records if resolved_field_path in view.field_paths
        )

    if not records:
        return _missing(
            input_name,
            selector,
            "No evidence record resolved for selector.",
            details={
                "record_id": selector.record_id,
                "field_path": resolved_field_path,
            },
            field_path=resolved_field_path,
        )
    if len(records) > 1 and selector.allow_multiple is not True:
        return _ambiguous(
            input_name,
            selector,
            "Evidence selector matched multiple records.",
            details={
                "record_ids": [evidence_record_id(view.record) for view in records],
                "field_path": resolved_field_path,
            },
            field_path=resolved_field_path,
        )

    if selector.output == "quote_bundle":
        bundles = [
            bundle
            for view in records
            if (
                bundle := _quote_bundle_for_evidence_record(
                    view,
                    selected_field_path=resolved_field_path,
                )
            )
            is not None
        ]
        if not bundles:
            return _missing_field(
                input_name,
                selector,
                "Evidence record quote bundle requires evidence_record_id and verified_quote.",
                field_path=resolved_field_path,
            )
        value = bundles if selector.allow_multiple is True else bundles[0]
        return _single_value(
            input_name,
            selector,
            value,
            field_path=resolved_field_path,
        )

    values: list[Any] = []
    for view in records:
        value, exists = _value_at_path(view.record, selector.path or "")
        if not exists:
            return _missing_field(
                input_name,
                selector,
                f"Evidence record path '{selector.path}' is missing.",
                field_path=resolved_field_path,
            )
        values.append(value)
    value = values if selector.allow_multiple is True else values[0]
    return _single_value(
        input_name,
        selector,
        value,
        field_path=resolved_field_path,
    )


def _quote_bundle_for_evidence_record(
    view: EvidenceRecordView,
    *,
    selected_field_path: str | None,
) -> dict[str, Any] | None:
    record = view.record
    record_id = evidence_record_id(record)
    verified_quote = record.get("verified_quote")
    if record_id is None or not isinstance(verified_quote, str) or not verified_quote:
        return None

    bundle: dict[str, Any] = {
        "evidence_record_id": record_id,
        "verified_quote": verified_quote,
    }
    field_path = selected_field_path or next(iter(view.field_paths), None)
    if field_path:
        bundle["field_path"] = field_path
    # Keep human-readable provenance on each quote. Canonical UUIDs stay in
    # the evidence workspace; validators rediscover missing local indexes via
    # search_document before reading/selecting source in this conversation.
    for key in (
        "chunk_index", "section", "subsection", "page", "document_id",
        "source_document_id", "figure_reference",
    ):
        if record.get(key) is not None:
            bundle[key] = record[key]
    return bundle


def _records_from_extraction_metadata(
    container: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    raw_metadata = container.get("extraction_metadata")
    if not isinstance(raw_metadata, Mapping):
        return []
    return _records_from_mapping(raw_metadata)


def _dedupe_records_by_id(
    records: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    deduped: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        record_id = evidence_record_id(record)
        if record_id is not None:
            if record_id in seen:
                continue
            seen.add(record_id)
        deduped.append(record)
    return tuple(deduped)


def _resolve_object_ref_selector(
    match: ValidatorBindingMatch,
    input_name: str,
    selector: DomainPackInputSelector,
) -> tuple[Any, _SelectorProblem | None]:
    if match.object_envelope is None:
        return _missing(
            input_name, selector, "object_ref selectors require an object target"
        )

    ref_candidates = _object_ref_candidates(match.object_envelope, selector)
    if not ref_candidates:
        return _missing(
            input_name,
            selector,
            "No object ref resolved for selector.",
            details={
                "object_type": selector.object_type,
                "field_path": selector.field_path,
            },
            field_path=selector.field_path,
        )
    if len(ref_candidates) > 1:
        return _ambiguous(
            input_name,
            selector,
            "Object ref selector matched multiple refs.",
            details={
                "refs": [
                    ref.model_dump(mode="json", exclude_none=True)
                    for ref in ref_candidates
                ]
            },
            field_path=selector.field_path,
        )

    ref = next(iter(ref_candidates))
    referenced_object = _object_for_ref(match.envelope, ref)
    if referenced_object is None:
        return _unresolved_ref(
            input_name,
            selector,
            "Object ref selector resolved a ref that is not present in the envelope.",
            details={"ref": ref.model_dump(mode="json", exclude_none=True)},
            field_path=selector.field_path,
        )

    if selector.path is None:
        return ref.model_dump(mode="json", exclude_none=True), None

    value, exists = _value_at_path(referenced_object.payload, selector.path)
    if not exists:
        return _missing_field(
            input_name,
            selector,
            f"Referenced object payload path '{selector.path}' is missing.",
            field_path=selector.field_path,
        )
    return _single_value(input_name, selector, value, field_path=selector.field_path)


def _object_ref_candidates(
    domain_object: CuratableObjectEnvelope,
    selector: DomainPackInputSelector,
) -> tuple[ObjectRef, ...]:
    refs: list[ObjectRef] = []
    if selector.field_path is not None:
        raw_ref, exists = _value_at_path(domain_object.payload, selector.field_path)
        if exists:
            raw_refs = raw_ref if isinstance(raw_ref, list) else [raw_ref]
            for item in raw_refs:
                ref = _coerce_object_ref(item)
                if ref is not None:
                    refs.append(ref)
    else:
        refs.extend(domain_object.object_refs)

    if selector.object_type is not None:
        refs = [ref for ref in refs if ref.object_type == selector.object_type]
    return tuple(refs)


def _coerce_object_ref(raw_ref: Any) -> ObjectRef | None:
    if isinstance(raw_ref, ObjectRef):
        return raw_ref
    if not isinstance(raw_ref, Mapping):
        return None
    try:
        return ObjectRef.model_validate(raw_ref)
    except ValidationError:
        return None


def _object_for_ref(
    envelope: DomainEnvelope,
    object_ref: ObjectRef,
) -> CuratableObjectEnvelope | None:
    ref_key = object_ref.ref_key()
    for domain_object in envelope.extracted_objects:
        if ref_key in domain_object.ref_keys():
            return domain_object
    return None


def _names_overruled_identity(path: str) -> bool:
    return any(
        segment.split("[", 1)[0].startswith(OVERRULED_KEY_PREFIX) for segment in str(path).split(".")
    )


def _single_value(
    input_name: str,
    selector: DomainPackInputSelector,
    value: Any,
    *,
    field_path: str | None = None,
) -> tuple[Any, _SelectorProblem | None]:
    if value is None:
        if not selector.required:
            return _OPTIONAL_INPUT_MISSING, None
        return _missing(
            input_name,
            selector,
            "Selector resolved a null value.",
            field_path=field_path,
        )
    if isinstance(value, list):
        if not value:
            return _missing(
                input_name,
                selector,
                "Selector resolved an empty list.",
                field_path=field_path,
            )
        if selector.allow_multiple is True:
            return value, None
        if len(value) > 1:
            return _ambiguous(
                input_name,
                selector,
                "Selector resolved multiple values.",
                details={"value_count": len(value)},
                field_path=field_path,
            )
        return value[0], None
    return value, None


def _missing(
    input_name: str,
    selector: DomainPackInputSelector,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    field_path: str | None = None,
) -> tuple[Any, _SelectorProblem | None]:
    if not selector.required:
        return _OPTIONAL_INPUT_MISSING, None
    return (
        None,
        _SelectorProblem(
            code="selector_missing",
            input_name=input_name,
            message=message,
            selector=selector,
            details=details or {},
            field_path=field_path,
        ),
    )


def _missing_field(
    input_name: str,
    selector: DomainPackInputSelector,
    message: str,
    *,
    field_path: str | None = None,
) -> tuple[Any, _SelectorProblem | None]:
    if not selector.required:
        return _OPTIONAL_INPUT_MISSING, None
    return (
        None,
        _SelectorProblem(
            code="selector_missing_field",
            input_name=input_name,
            message=message,
            selector=selector,
            details={},
            field_path=field_path,
        ),
    )


def _ambiguous(
    input_name: str,
    selector: DomainPackInputSelector,
    message: str,
    *,
    details: dict[str, Any],
    field_path: str | None = None,
) -> tuple[Any, _SelectorProblem]:
    return (
        None,
        _SelectorProblem(
            code="selector_ambiguous",
            input_name=input_name,
            message=message,
            selector=selector,
            details=details,
            field_path=field_path,
        ),
    )


def _unresolved_ref(
    input_name: str,
    selector: DomainPackInputSelector,
    message: str,
    *,
    details: dict[str, Any],
    field_path: str | None = None,
) -> tuple[Any, _SelectorProblem]:
    return (
        None,
        _SelectorProblem(
            code="selector_unresolved_ref",
            input_name=input_name,
            message=message,
            selector=selector,
            details=details,
            field_path=field_path,
        ),
    )


def _route_problem(match: ValidatorBindingMatch) -> _SelectorProblem:
    """Why a routed binding's target selects no route."""

    binding = match.binding
    selector = DomainPackInputSelector(source="payload", path=binding.route_by_path)
    if match.object_envelope is None:
        return _SelectorProblem(
            code="selector_missing",
            input_name="route_by",
            message="routed bindings require an object target",
            selector=selector,
            details={},
        )
    resolved_path = _element_indexed_path(match, binding.route_by_path or "")
    value, exists = _value_at_path(match.object_envelope.payload, resolved_path)
    routes = sorted(binding.routes or ())
    if not exists or value is None or value == "":
        return _SelectorProblem(
            code="selector_missing",
            input_name="route_by",
            message=f"Payload path '{resolved_path}' is missing, so no validator route applies.",
            selector=selector,
            details={"routes": routes},
            field_path=resolved_path,
        )
    return _SelectorProblem(
        code="selector_unrouted",
        input_name="route_by",
        message=(
            f"Payload path '{resolved_path}' value {value!r} names no validator route "
            f"(routes: {', '.join(routes)})."
        ),
        selector=selector,
        details={"route_value": value, "routes": routes},
        field_path=resolved_path,
    )


def _problem_finding(
    match: ValidatorBindingMatch,
    problem: _SelectorProblem,
) -> ValidationFinding:
    object_ref = (
        match.object_envelope.to_object_ref() if match.object_envelope else None
    )
    field_ref = (
        FieldRef(object_ref=object_ref, field_path=problem.field_path)
        if object_ref is not None and problem.field_path is not None
        else None
    )
    # Mirror structural_checks: a blocking binding's selector failure is a submission
    # BLOCKER (the displayed severity reflects the real readiness gate, which keys on the
    # binding's blocking+required policy, not the severity word); non-blocking bindings stay
    # ERROR. `blocking` is only ever true for active bindings (validation_registry).
    severity = (
        ValidationFindingSeverity.BLOCKER
        if match.binding.blocking
        else ValidationFindingSeverity.ERROR
    )
    return ValidationFinding(
        severity=severity,
        code=problem.code,
        message=(
            f"Validator binding '{match.binding.binding_id}' input "
            f"'{problem.input_name}' could not be selected: {problem.message}"
        ),
        object_ref=object_ref if field_ref is None else None,
        field_ref=field_ref,
        details={
            "validation_metadata": {
                **match.binding.identity_details(),
                "target": match.target_details(),
            },
            "selector_problem": {
                "code": problem.code,
                "input_name": problem.input_name,
                "selector": problem.selector.model_dump(mode="json", exclude_none=True),
                **problem.details,
            },
        },
    )


def _validation_target(
    match: ValidatorBindingMatch,
    selected_inputs: dict[str, Any],
) -> ValidationTarget:
    details = match.target_details()
    object_id = details.get("object_id") or details.get("pending_ref_id")
    return ValidationTarget(
        domain_pack_id=match.envelope.domain_pack_id,
        object_type=match.object_type,
        object_id=object_id,
        object_role=details.get("object_role"),
        field_path=match.field_path,
        expected_fields=list(match.binding.expected_result_fields),
        optional_fields=list(match.binding.optional_result_fields) or None,
        input_values=selected_inputs,
    )


def _evidence_records_for_target(match: ValidatorBindingMatch) -> list[dict[str, Any]]:
    """The record's evidence this binding receives (see ``evidence_scope``)."""

    if match.object_envelope is None:
        return []
    whole_record = reads_record_evidence(match.binding.input_fields)
    records = _projected_evidence_records(match.envelope, match.object_envelope, whole_record=whole_record)
    if not whole_record:
        records = binding_evidence(
            records,
            own_paths=_binding_own_field_paths(match),
            record_binding_paths=match.record_binding_paths,
            payload=match.object_envelope.payload,
        )
    return [copy.deepcopy(dict(view.record)) for view in records]


def _binding_own_field_paths(match: ValidatorBindingMatch) -> tuple[str, ...]:
    """The fields this binding validates and reads, resolved to its element."""

    binding = match.binding
    declared = [*binding.field_paths]
    if binding.route_by_path:
        declared.append(binding.route_by_path)
    declared.extend(
        path
        for selector in binding.input_fields.values()
        if (path := selector_field_path(selector)) is not None
    )
    paths = [match.field_path] if match.field_path is not None else []
    paths.extend(_element_indexed_path(match, path) for path in declared)
    return tuple(dict.fromkeys(paths))


def _projected_evidence_records(
    envelope: DomainEnvelope, obj: CuratableObjectEnvelope, *, whole_record: bool
) -> tuple[EvidenceRecordView, ...]:
    records = tuple(
        EvidenceRecordView(record, evidence_record_field_paths(record))
        for record in candidate_evidence_records(envelope, obj)
    )
    if not any("[" in label for view in records for label in view.field_paths):
        return records
    refs = obj.metadata.get("validation_history", {})
    refs_by_owner = {
        key: owner_refs
        for owner in envelope.extracted_objects
        if (owner_refs := owner.metadata.get("validation_history", {})).get("evidence_label_anchors")
        for key in owner.ref_keys()
    }
    if not refs_by_owner:
        return records
    from src.lib.validation_history.evidence_labels import projected_evidence_record

    return tuple(
        projected for view in records
        if (projected := projected_evidence_record(view, refs, refs_by_owner, whole_record=whole_record)) is not None
    )


def candidate_evidence_records(
    envelope: DomainEnvelope,
    domain_object: CuratableObjectEnvelope,
) -> tuple[Mapping[str, Any], ...]:
    object_records = [
        *_records_from_mapping(domain_object.payload),
        *_records_from_mapping(domain_object.metadata),
        *_records_from_extraction_metadata(domain_object.metadata),
    ]
    if not domain_object.evidence_record_ids:
        return _dedupe_records_by_id(object_records)

    raw_records = [
        *object_records,
        *_records_from_mapping(envelope.metadata),
        *_records_from_extraction_metadata(envelope.metadata),
    ]
    deduped_records = _dedupe_records_by_id(raw_records)

    by_id = {
        record_id: record
        for record in deduped_records
        if (record_id := evidence_record_id(record)) is not None
    }
    return tuple(
        by_id[record_id]
        for record_id in dict.fromkeys(domain_object.evidence_record_ids)
        if record_id in by_id
    )


def _records_from_mapping(container: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_records = container.get("evidence_records")
    if not isinstance(raw_records, list):
        return []
    return [record for record in raw_records if isinstance(record, Mapping)]


def _value_at_path(container: Mapping[str, Any], field_path: str) -> tuple[Any, bool]:
    current: Any = container
    for part in parse_field_path(field_path):
        if isinstance(part, str):
            if not isinstance(current, Mapping) or part not in current:
                return None, False
            current = current[part]
            continue
        if (
            not isinstance(current, Sequence)
            or isinstance(current, (str, bytes, bytearray))
            or part >= len(current)
        ):
            return None, False
        current = current[part]
    return current, True
