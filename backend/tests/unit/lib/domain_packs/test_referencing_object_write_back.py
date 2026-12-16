"""Validator results reach the objects that reference the validated target (ALL-1283).

A binding validates one target object. A pack declares, on another object's
fields, that the same result belongs there too: ``validation_result_binding_id``
names the binding, and a scalar field names the result field it receives
(``validation_result_field``); an object_ref field receives the validated
reference of its type. Only objects holding an object_ref to the target change.
"""

from __future__ import annotations

from tests.validation_history_unit_support import result_with_history_receipt

from pathlib import Path
from typing import Any

import pytest

from src.lib.domain_packs.input_selectors import build_domain_validation_request
from src.lib.domain_packs.materialization import (
    ValidatorResultMaterializationInput,
    materialize_validator_results_into_envelope,
)
from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.resolvable_values import unresolved_value
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry,
    ValidationBindingState,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    ObjectRef,
)
from src.schemas.domain_pack_metadata import (
    DomainPackFieldDefinition,
    DomainPackFieldType,
    DomainPackMetadata,
    DomainPackModelDefinition,
    DomainPackObjectDefinition,
)
from src.schemas.domain_validator import DomainValidatorResultBase


pytestmark = pytest.mark.provider_agnostic_domain_pack

BINDING_ID = "gallery.maker_lookup"
_WRITE_BACK = {"validation_result_binding_id": BINDING_ID}


def _field(path: str, field_type=DomainPackFieldType.STRING, **kwargs: Any) -> DomainPackFieldDefinition:
    return DomainPackFieldDefinition(field_path=path, field_type=field_type, **kwargs)


def _metadata(*, loan_binding_id: str = BINDING_ID) -> DomainPackMetadata:
    return DomainPackMetadata(
        pack_id="gallery.catalog",
        display_name="Gallery catalog",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": BINDING_ID,
                        "display_name": "Maker lookup",
                        "validator_agent": {"package_id": "gallery.validators", "agent_id": "maker"},
                        "applies_to": {
                            "domain_pack_id": "gallery.catalog",
                            "object_types": ["MakerMention"],
                            "field_paths": ["mention.text"],
                        },
                        "input_fields": {"mention": {"source": "payload", "path": "mention.text"}},
                        "expected_result_fields": {
                            "curie": "maker.primary_external_id",
                            "name": "maker.maker_name",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        model_definitions=[
            # The acquisition root is a declared resolvable value (its maker).
            DomainPackModelDefinition(
                model_id="AcquisitionPayload",
                display_name="Acquisition payload",
                metadata={"display": {"label": "maker_name", "id": "maker_id", "mention": "mention"}},
            ),
        ],
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="MakerMention",
                display_name="Maker mention",
                metadata={"object_role": "metadata_only"},
                fields=[_field("mention.text")],
            ),
            DomainPackObjectDefinition(
                object_type="Maker",
                display_name="Maker",
                metadata={"object_role": "validated_reference"},
                fields=[
                    _field("primary_external_id", required=True),
                    _field("maker_name", required=True),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="Acquisition",
                display_name="Acquisition",
                model_ref="AcquisitionPayload",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field("mention"),
                    _field(
                        "maker",
                        DomainPackFieldType.OBJECT_REF,
                        object_type_ref="Maker",
                        metadata=_WRITE_BACK,
                    ),
                    _field("maker_id", metadata={**_WRITE_BACK, "validation_result_field": "curie"}),
                    _field("maker_name", metadata={**_WRITE_BACK, "validation_result_field": "name"}),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="Loan",
                display_name="Loan",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field(
                        "lender_id",
                        metadata={
                            "validation_result_binding_id": loan_binding_id,
                            "validation_result_field": "curie",
                        },
                    ),
                ],
            ),
        ],
    )


_MENTION_REF = ObjectRef(pending_ref_id="maker-mention-1", object_type="MakerMention")


def _envelope() -> DomainEnvelope:
    return DomainEnvelope(
        envelope_id="gallery-env",
        domain_pack_id="gallery.catalog",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="MakerMention",
                pending_ref_id="maker-mention-1",
                payload={"mention": {"text": "the Delft workshop"}},
            ),
            CuratableObjectEnvelope(
                object_type="Acquisition",
                pending_ref_id="acquisition-1",
                payload={
                    **unresolved_value(
                        "the Delft workshop", identity_keys=("maker_id", "maker_name")
                    ),
                    "year": 1702,
                },
                object_refs=[_MENTION_REF],
            ),
            # References the target, but its declared fields name another binding.
            CuratableObjectEnvelope(
                object_type="Loan",
                pending_ref_id="loan-1",
                payload={"lender": "a private collection"},
                object_refs=[_MENTION_REF],
            ),
            # Declares the binding but does not reference the validated target.
            CuratableObjectEnvelope(
                object_type="Acquisition",
                pending_ref_id="acquisition-unlinked",
                payload=unresolved_value(
                    "an unknown potter", identity_keys=("maker_id", "maker_name")
                ),
            ),
        ],
    )


def _materialize(
    envelope: DomainEnvelope,
    metadata: DomainPackMetadata,
    **result_fields: Any,
):
    registry = DomainPackValidationRegistry.from_domain_pack(
        LoadedDomainPack(
            pack_id=metadata.pack_id,
            display_name=metadata.display_name,
            version=metadata.version,
            pack_path=Path("."),
            metadata_path=Path("."),
            metadata=metadata,
        )
    )
    match = registry.match_bindings(envelope, states=[ValidationBindingState.ACTIVE])[0]
    request = build_domain_validation_request(match).request
    assert request is not None
    result = result_with_history_receipt(DomainValidatorResultBase.model_validate(
        {
            "request_id": request.request_id,
            "validator_binding_id": request.validator_binding_id,
            "validator_agent": request.validator_agent,
            "target": request.target,
            "resolved_values": {},
            "resolved_objects": [],
            "missing_expected_fields": [],
            "candidates": [],
            "lookup_attempts": [],
            "curator_message": "Maker checked.",
            "explanation": "Fixture maker decision.",
            **result_fields,
        }
    ))
    return materialize_validator_results_into_envelope(
        envelope,
        metadata,
        [ValidatorResultMaterializationInput(match=match, request=request, result=result)],
    )


def _by_ref(envelope: DomainEnvelope, pending_ref_id: str) -> CuratableObjectEnvelope:
    return next(obj for obj in envelope.extracted_objects if obj.pending_ref_id == pending_ref_id)


_RESOLVED = {
    "status": "resolved",
    "resolved_values": {"curie": "GAL:M0042", "name": "De Grieksche A"},
}


def test_resolved_result_writes_declared_fields_and_ref_onto_the_referencing_object():
    envelope = _envelope()
    result = _materialize(envelope, _metadata(), **_RESOLVED)
    acquisition = _by_ref(result.envelope, "acquisition-1")

    assert acquisition.payload == {
        "mention": "the Delft workshop",
        "maker_id": "GAL:M0042",
        "maker_name": "De Grieksche A",
        "resolution_state": "resolved",
        "lookup_outcome": "matched",
        "validator_explanation": "Fixture maker decision.",
        "validator_curator_message": "Maker checked.",
        "year": 1702,
    }
    maker = next(obj for obj in result.envelope.extracted_objects if obj.object_type == "Maker")
    assert maker.to_object_ref() in acquisition.object_refs
    assert _MENTION_REF in acquisition.object_refs
    [event] = acquisition.metadata["validator_resolved_value_materialization"]
    assert event["source"] == "domain_validator_referenced_target"
    assert event["validator_binding_id"] == BINDING_ID
    assert event["validated_target"] == {
        "pending_ref_id": "maker-mention-1",
        "object_type": "MakerMention",
    }
    assert event["materialized_field_paths"] == ["maker_id", "maker_name"]


def test_only_objects_referencing_the_target_and_naming_the_binding_change():
    envelope = _envelope()
    result = _materialize(envelope, _metadata(loan_binding_id="gallery.other_lookup"), **_RESOLVED)

    for pending_ref_id in ("loan-1", "acquisition-unlinked"):
        assert _by_ref(result.envelope, pending_ref_id) == _by_ref(envelope, pending_ref_id)


def test_plain_scalar_fields_are_written_without_contract_state():
    envelope = _envelope()
    result = _materialize(envelope, _metadata(), **_RESOLVED)
    loan = _by_ref(result.envelope, "loan-1")

    assert loan.payload == {"lender": "a private collection", "lender_id": "GAL:M0042"}
    assert "resolution_state" not in loan.payload


def test_unresolved_result_records_only_the_outcome_on_the_referencing_value():
    envelope = _envelope()
    result = _materialize(
        envelope,
        _metadata(),
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    )
    acquisition = _by_ref(result.envelope, "acquisition-1")
    before = _by_ref(envelope, "acquisition-1")

    assert acquisition.payload == {
        **before.payload,
        "resolution_state": "unresolved",
        "lookup_outcome": "ambiguous",
        "validator_explanation": "Fixture maker decision.",
        "validator_curator_message": "Maker checked.",
    }
    assert acquisition.payload["maker_id"] is None
    assert acquisition.payload["maker_name"] is None
    assert acquisition.object_refs == before.object_refs
    assert "validator_resolved_value_materialization" not in acquisition.metadata
    # A plain scalar receives nothing from an unresolved result.
    assert _by_ref(result.envelope, "loan-1") == _by_ref(envelope, "loan-1")


def test_resolved_result_missing_a_declared_field_writes_nothing_but_the_outcome():
    envelope = _envelope()
    result = _materialize(
        envelope,
        _metadata(),
        status="resolved",
        resolved_values={"curie": "GAL:M0042"},
        missing_expected_fields=["name"],
    )
    acquisition = _by_ref(result.envelope, "acquisition-1")

    assert acquisition.payload["resolution_state"] == "unresolved"
    assert acquisition.payload["lookup_outcome"] == "missing_expected_result_field"
    assert acquisition.payload["maker_id"] is None
    assert acquisition.object_refs == [_MENTION_REF]
    assert _by_ref(result.envelope, "loan-1") == _by_ref(envelope, "loan-1")


def test_a_later_unresolved_result_overrules_the_referencing_value():
    resolved = _materialize(_envelope(), _metadata(), **_RESOLVED).envelope
    result = _materialize(
        resolved,
        _metadata(),
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 0,
                "outcome": "not_found",
            }
        ],
    )
    acquisition = _by_ref(result.envelope, "acquisition-1")

    assert acquisition.payload["resolution_state"] == "unresolved"
    assert acquisition.payload["lookup_outcome"] == "not_found"
    assert acquisition.payload["maker_id"] is None
    assert acquisition.payload["maker_name"] is None
    # The overruled identity is kept only as overruled_<key> hints.
    assert acquisition.payload["overruled_maker_id"] == "GAL:M0042"
    assert acquisition.payload["overruled_maker_name"] == "De Grieksche A"
    assert acquisition.payload["mention"] == "the Delft workshop"
    # The link to the validated Maker is stale on an unresolved value, so it is dropped.
    assert acquisition.object_refs == [_MENTION_REF]
    assert any(obj.object_type == "Maker" for obj in result.envelope.extracted_objects)


def test_a_stale_copied_override_on_the_referencing_value_follows_its_source():
    import copy

    from src.lib.domain_packs.resolvable_values import apply_curator_identity

    envelope = _envelope()
    objects = []
    for obj in envelope.extracted_objects:
        if obj.pending_ref_id == "acquisition-1":
            payload = copy.deepcopy(obj.payload)
            apply_curator_identity(
                payload,
                {"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
                identity_keys=("maker_id", "maker_name"),
                id_key="maker_id",
                label_key="maker_name",
                actor_id="curator-1", actor_display_name="curator-1",
                at="2026-09-23T20:00:00Z",
            )
            obj = obj.model_copy(update={"payload": payload})
        objects.append(obj)
    curated = envelope.model_copy(update={"extracted_objects": objects})

    result = _materialize(curated, _metadata(), **_RESOLVED)
    acquisition = _by_ref(result.envelope, "acquisition-1")

    # The referencing value only mirrors its source: it takes the validated identity.
    assert acquisition.payload["maker_id"] == "GAL:M0042"
    assert acquisition.payload["maker_name"] == "De Grieksche A"
    assert acquisition.payload["lookup_outcome"] == "matched"
    assert "curator_override" not in acquisition.payload


# --- A mirroring value is a pass-through edit surface ------------------------------------------


def _mirrored_metadata() -> DomainPackMetadata:
    """The maker mention holds a declared resolvable maker value the acquisition mirrors."""

    metadata = _metadata()
    objects = []
    for obj in metadata.object_definitions:
        if obj.object_type == "MakerMention":
            obj = obj.model_copy(update={"fields": [
                *obj.fields,
                _field("maker", DomainPackFieldType.OBJECT, metadata={"display": {
                    "label": "maker_name", "id": "primary_external_id", "mention": "mention",
                }}),
                _field("maker.mention"),
                _field("maker.primary_external_id", metadata={"editable": True}),
                _field("maker.maker_name", metadata={"editable": True}),
            ]})
        elif obj.object_type == "Acquisition":
            obj = obj.model_copy(update={"fields": [
                field.model_copy(update={"metadata": {**field.metadata, "editable": True}})
                if field.field_path in {"maker_id", "maker_name"}
                else field
                for field in obj.fields
            ]})
        objects.append(obj)
    return metadata.model_copy(update={"object_definitions": objects})


def _mirrored_envelope() -> DomainEnvelope:
    envelope = _envelope()
    objects = []
    for obj in envelope.extracted_objects:
        if obj.object_type == "MakerMention":
            obj = obj.model_copy(update={
                "object_id": "maker-mention-1",
                "payload": {
                    **obj.payload,
                    "maker": unresolved_value(
                        "the Delft workshop", identity_keys=("primary_external_id", "maker_name")
                    ),
                },
            })
        elif obj.pending_ref_id == "acquisition-1":
            obj = obj.model_copy(update={
                "object_id": "acquisition-1",
                "object_refs": [ObjectRef(object_id="maker-mention-1", object_type="MakerMention")],
            })
        else:
            continue
        objects.append(obj)
    return envelope.model_copy(update={"extracted_objects": objects})


def _loaded(metadata: DomainPackMetadata) -> LoadedDomainPack:
    return LoadedDomainPack(
        pack_id=metadata.pack_id, display_name=metadata.display_name, version=metadata.version,
        pack_path=Path("."), metadata_path=Path("."), metadata=metadata,
    )


def _curator_patch(envelope, object_id, field_path, value, *, before, identity=True):
    from src.lib.domain_envelopes.patches import (
        EnvelopeFieldPatch,
        EnvelopeFieldPatchOperation,
        apply_curator_field_patch,
    )

    return apply_curator_field_patch(
        envelope,
        _loaded(_mirrored_metadata()),
        EnvelopeFieldPatch(
            envelope_id=envelope.envelope_id, expected_revision=1, object_id=object_id,
            field_path=field_path, before=before, value=value,
            operation=(
                EnvelopeFieldPatchOperation.REPLACE_IDENTITY if identity
                else EnvelopeFieldPatchOperation.REPLACE
            ),
        ),
        current_revision=1, actor_id="curator-7", actor_display_name="Curator Seven",
    )


def test_an_override_on_the_mirroring_value_is_applied_to_the_value_it_follows():
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus

    identity = {"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"}
    result = _curator_patch(
        _mirrored_envelope(), "acquisition-1", "maker_id", identity,
        before={"maker_id": None, "maker_name": None},
    )

    assert result.status is EnvelopeFieldPatchStatus.ACCEPTED, result.errors
    mention = _by_ref(result.envelope, "maker-mention-1")
    acquisition = _by_ref(result.envelope, "acquisition-1")
    assert mention.payload["maker"]["primary_external_id"] == "GAL:M0007"
    assert mention.payload["maker"]["maker_name"] == "De Porceleyne Fles"
    assert mention.payload["maker"]["lookup_outcome"] == "curator_override"
    # The mirroring value follows straight away, with the same override record.
    assert {key: acquisition.payload[key] for key in identity} == identity
    assert acquisition.payload["lookup_outcome"] == "curator_override"
    assert acquisition.payload["curator_override"] == mention.payload["maker"]["curator_override"]
    assert mention.payload["maker"]["curator_override"]["actor_display_name"] == "Curator Seven"
    [event] = mention.metadata["curator_resolution_overrides"]
    assert (event["via_object_id"], event["via_field_path"]) == ("acquisition-1", "maker_id")


def test_a_mirroring_value_takes_no_edit_of_its_own():
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus

    envelope = _mirrored_envelope()
    leaf = _curator_patch(envelope, "acquisition-1", "maker_id", "GAL:M0007", before=None, identity=False)
    extra = _curator_patch(
        envelope, "acquisition-1", "maker_id",
        {"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles", "year": 1703},
        before={"maker_id": None, "maker_name": None, "year": 1702},
    )

    assert leaf.status is EnvelopeFieldPatchStatus.REJECTED
    assert "follows a value validated on a linked object" in leaf.errors[0]
    assert extra.status is EnvelopeFieldPatchStatus.REJECTED
    assert "cannot change year" in extra.errors[0]


def test_no_validated_reference_is_added_for_a_value_a_curator_override_sets():
    """A resolved result for an overridden value appends and links no validated reference object."""

    from src.lib.domain_packs.resolvable_values import apply_curator_identity

    metadata = _metadata()
    mention_definition = metadata.object_definitions[0].model_copy(update={"fields": [
        _field("mention.text"),
        _field("maker", DomainPackFieldType.OBJECT,
               metadata={"display": {"label": "maker_name", "id": "primary_external_id", "mention": "mention"}}),
        _field("maker.primary_external_id"),
        _field("maker.maker_name"),
    ]})
    metadata = metadata.model_copy(update={
        "object_definitions": [mention_definition, *metadata.object_definitions[1:]],
    })

    def envelope_with(maker):
        base = _envelope()
        mention = base.extracted_objects[0].model_copy(update={"payload": {
            "mention": {"text": "the Delft workshop"}, "maker": maker}})
        return base.model_copy(update={"extracted_objects": [mention, *base.extracted_objects[1:]]})

    staged = unresolved_value("the Delft workshop", identity_keys=("primary_external_id", "maker_name"))
    validated = _materialize(envelope_with(staged), metadata, **_RESOLVED)
    assert any(obj.object_type == "Maker" for obj in validated.envelope.extracted_objects)

    overridden = unresolved_value("the Delft workshop", identity_keys=("primary_external_id", "maker_name"))
    apply_curator_identity(overridden, {"primary_external_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
                           identity_keys=("primary_external_id", "maker_name"), id_key="primary_external_id",
                           label_key="maker_name", actor_id="curator-1", actor_display_name="curator-1", at="2026-09-24T00:00:00Z")
    result = _materialize(envelope_with(overridden), metadata, **_RESOLVED)
    assert not any(obj.object_type == "Maker" for obj in result.envelope.extracted_objects)
    assert result.envelope.extracted_objects[0].payload["maker"]["primary_external_id"] == "GAL:M0007"


# --- Validator findings follow declared write-back onto referencing objects --------------------


def _findings_by_field(envelope: DomainEnvelope, pending_ref_id: str) -> dict[str, list[Any]]:
    by_field: dict[str, list[Any]] = {}
    for finding in envelope.validation_findings:
        if finding.field_ref is None:
            continue
        if finding.field_ref.object_ref.pending_ref_id != pending_ref_id and (
            finding.field_ref.object_ref.object_id != pending_ref_id
        ):
            continue
        by_field.setdefault(finding.field_ref.field_path, []).append(finding)
    return by_field


def test_validator_findings_project_onto_referencing_object_write_back_fields():
    from src.lib.curation_workspace.validation_runtime import domain_envelope_field_validation_results
    from src.schemas.curation_workspace import FieldValidationStatus
    from src.schemas.domain_envelope import ValidationFindingSeverity, ValidationFindingStatus

    resolved = _materialize(_envelope(), _metadata(loan_binding_id="gallery.other_lookup"), **_RESOLVED)
    acq_findings = _findings_by_field(resolved.envelope, "acquisition-1")
    assert set(acq_findings) == {"maker_id", "maker_name"}
    for field_path in ("maker_id", "maker_name"):
        [finding] = acq_findings[field_path]
        assert finding.status is ValidationFindingStatus.RESOLVED
        assert finding.severity is ValidationFindingSeverity.INFO
        assert finding.code == "domain_pack.validator_resolved"
    # Objects referencing another binding or not referencing the target get no findings.
    assert _findings_by_field(resolved.envelope, "loan-1") == {}
    assert _findings_by_field(resolved.envelope, "acquisition-unlinked") == {}

    field_results, _ = domain_envelope_field_validation_results(
        resolved.envelope,
        envelope_revision=1,
        object_id="acquisition-1",
        field_keys=["maker_id", "maker_name", "mention"],
    )
    assert field_results["maker_id"].status is FieldValidationStatus.VALIDATED
    assert field_results["maker_name"].status is FieldValidationStatus.VALIDATED
    assert field_results["mention"].status is FieldValidationStatus.SKIPPED

    unresolved = _materialize(
        _envelope(),
        _metadata(),
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    )
    ambiguous_findings = _findings_by_field(unresolved.envelope, "acquisition-1")
    assert set(ambiguous_findings) == {"maker_id", "maker_name"}
    for field_path in ("maker_id", "maker_name"):
        [finding] = ambiguous_findings[field_path]
        assert finding.status is ValidationFindingStatus.OPEN
        assert finding.code == "domain_pack.validator_unresolved"
        assert finding.details["failure_classification"] == "ambiguous"
    assert set(_findings_by_field(unresolved.envelope, "loan-1")) == {"lender_id"}
    assert _findings_by_field(unresolved.envelope, "acquisition-unlinked") == {}

    unresolved_results, _ = domain_envelope_field_validation_results(
        unresolved.envelope,
        envelope_revision=1,
        object_id="acquisition-1",
        field_keys=["maker_id", "maker_name"],
    )
    assert unresolved_results["maker_id"].status is FieldValidationStatus.AMBIGUOUS
    assert unresolved_results["maker_name"].status is FieldValidationStatus.AMBIGUOUS


def test_pre_existing_curator_override_projects_override_findings_onto_referencing_object():
    from src.lib.domain_packs.resolvable_values import apply_curator_identity
    from src.schemas.domain_envelope import ValidationFindingSeverity, ValidationFindingStatus

    envelope = _mirrored_envelope()
    mention = _by_ref(envelope, "maker-mention-1")
    overridden_maker = dict(mention.payload["maker"])
    apply_curator_identity(
        overridden_maker,
        {"primary_external_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
        identity_keys=("primary_external_id", "maker_name"),
        id_key="primary_external_id",
        label_key="maker_name",
        actor_id="curator-1",
        actor_display_name="Curator One",
        at="2026-09-24T00:00:00Z",
    )
    curated = envelope.model_copy(
        update={
            "extracted_objects": [
                mention.model_copy(update={"payload": {**mention.payload, "maker": overridden_maker}})
                if obj.object_id == "maker-mention-1"
                else obj
                for obj in envelope.extracted_objects
            ]
        }
    )

    result = _materialize(
        curated,
        _mirrored_metadata(),
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 0,
                "outcome": "not_found",
            }
        ],
    )
    acq_findings = _findings_by_field(result.envelope, "acquisition-1")
    assert set(acq_findings) == {"maker_id", "maker_name"}
    for field_path in ("maker_id", "maker_name"):
        [finding] = acq_findings[field_path]
        assert finding.status is ValidationFindingStatus.RESOLVED
        assert finding.severity is ValidationFindingSeverity.INFO
        assert finding.code == "domain_pack.curator_override"


def test_post_validation_curator_override_settles_referencing_object_findings():
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus
    from src.schemas.domain_envelope import ValidationFindingStatus

    unresolved = _materialize(
        _mirrored_envelope(),
        _mirrored_metadata(),
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    ).envelope

    assert all(
        finding.status is ValidationFindingStatus.OPEN
        for findings in _findings_by_field(unresolved, "acquisition-1").values()
        for finding in findings
    )

    patched = _curator_patch(
        unresolved,
        "acquisition-1",
        "maker_id",
        {"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
        before={"maker_id": None, "maker_name": None},
    )
    assert patched.status is EnvelopeFieldPatchStatus.ACCEPTED, patched.errors
    assert all(
        finding.status is ValidationFindingStatus.RESOLVED
        for findings in _findings_by_field(patched.envelope, "maker-mention-1").values()
        for finding in findings
    )
    acq_findings = _findings_by_field(patched.envelope, "acquisition-1")
    assert set(acq_findings) == {"maker_id", "maker_name"}
    assert all(
        finding.status is ValidationFindingStatus.RESOLVED
        for findings in acq_findings.values()
        for finding in findings
    )


def test_waived_validator_finding_on_referencing_object_projects_as_overridden():
    from src.lib.curation_workspace.validation_runtime import domain_envelope_field_validation_results
    from src.lib.domain_packs.materialization import project_validation_summary_projections
    from src.schemas.curation_workspace import (
        DomainEnvelopeValidationStatus,
        FieldValidationStatus,
    )
    from src.schemas.domain_envelope import ValidationFindingStatus

    metadata = _metadata()
    active_binding = {
        **metadata.metadata["validator_bindings"]["active"][0],
        "curator_override": {"allowed": True},
    }
    waivable_metadata = metadata.model_copy(
        update={
            "metadata": {
                **metadata.metadata,
                "validator_bindings": {
                    "active": [active_binding],
                    "under_development": [],
                },
            }
        }
    )

    unresolved = _materialize(
        _envelope(),
        waivable_metadata,
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    ).envelope

    acq_findings = _findings_by_field(unresolved, "acquisition-1")
    assert set(acq_findings) == {"maker_id", "maker_name"}
    for field_path in ("maker_id", "maker_name"):
        [finding] = acq_findings[field_path]
        assert finding.details["validation_metadata"]["curator_override"] == {"allowed": True}

    waived_envelope = unresolved.model_copy(
        update={
            "validation_findings": [
                finding.model_copy(update={"status": ValidationFindingStatus.WAIVED})
                if finding.field_ref is not None
                and finding.field_ref.object_ref.pending_ref_id == "acquisition-1"
                and finding.field_ref.field_path == "maker_id"
                else finding
                for finding in unresolved.validation_findings
            ]
        }
    )
    summaries = {
        summary.field_path: summary.status
        for summary in project_validation_summary_projections(
            waived_envelope,
            envelope_revision=1,
            object_id="acquisition-1",
        )
        if summary.field_path is not None
    }
    assert summaries["maker_id"] is DomainEnvelopeValidationStatus.WAIVED
    assert summaries["maker_name"] is DomainEnvelopeValidationStatus.UNRESOLVED

    field_results, _ = domain_envelope_field_validation_results(
        waived_envelope,
        envelope_revision=1,
        object_id="acquisition-1",
        field_keys=["maker_id", "maker_name"],
    )
    assert field_results["maker_id"].status is FieldValidationStatus.OVERRIDDEN
    assert field_results["maker_name"].status is FieldValidationStatus.AMBIGUOUS


def test_composite_field_level_rejected_candidates_stays_unresolved_not_validated():
    from src.lib.curation_workspace.validation_runtime import (
        domain_envelope_field_validation_results,
        increment_validation_count,
    )
    from src.schemas.curation_workspace import CurationValidationCounts, FieldValidationStatus
    from src.schemas.domain_envelope import ValidationFindingStatus

    composite_binding = "gallery.composite_lookup"
    wb = {"validation_result_binding_id": composite_binding}
    metadata = DomainPackMetadata(
        pack_id="gallery.composite",
        display_name="Gallery composite",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": composite_binding,
                        "display_name": "Composite lookup",
                        "validator_agent": {"package_id": "gallery.validators", "agent_id": "composite"},
                        "applies_to": {
                            "domain_pack_id": "gallery.composite",
                            "object_types": ["WorkMention"],
                            "field_paths": ["mention.text"],
                        },
                        "input_fields": {"mention": {"source": "payload", "path": "mention.text"}},
                        "expected_result_fields": {
                            "maker_curie": "maker.curie",
                            "style_curie": "style.curie",
                            "period_curie": "period.curie",
                        },
                        "required": True,
                        "blocking": True,
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="WorkMention",
                display_name="Work mention",
                metadata={"object_role": "metadata_only"},
                fields=[
                    _field("mention.text"),
                    _field("maker", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("maker.curie"),
                    _field("style", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("style.curie"),
                    _field("period", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("period.curie"),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="CatalogRow",
                display_name="Catalog row",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field("maker_id", metadata={**wb, "validation_result_field": "maker_curie"}),
                    _field("style_id", metadata={**wb, "validation_result_field": "style_curie"}),
                    _field("period_id", metadata={**wb, "validation_result_field": "period_curie"}),
                ],
            ),
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="composite-env",
        domain_pack_id="gallery.composite",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="WorkMention",
                pending_ref_id="work-mention-1",
                payload={
                    "mention": {"text": "Delft blue vase"},
                    "maker": unresolved_value("Delft", identity_keys=("curie",)),
                    "style": unresolved_value("baroque", identity_keys=("curie",)),
                    "period": unresolved_value("17th c.", identity_keys=("curie",)),
                },
            ),
            CuratableObjectEnvelope(
                object_type="CatalogRow",
                pending_ref_id="catalog-row-1",
                payload={
                    "label": "Delft blue vase",
                    # Pre-existing values to verify partial composite write-back:
                    # style_id is explicitly unresolved -> cleared;
                    # period_id is omitted by the composite validator -> preserved.
                    "style_id": "GAL:OLD_STYLE",
                    "period_id": "GAL:P17",
                },
                object_refs=[ObjectRef(pending_ref_id="work-mention-1", object_type="WorkMention")],
            ),
        ],
    )

    result = _materialize(
        envelope,
        metadata,
        status="resolved",
        resolved_values={"maker_curie": "GAL:M1"},
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "composite_search",
                "query": {"mention": "Delft blue vase"},
                "result_count": 3,
                "outcome": "success",
            }
        ],
        field_resolutions={
            "maker": {
                "status": "resolved",
                "resolved_values": {"maker_curie": "GAL:M1"},
                "lookup_outcome": "matched",
                "explanation": "Matched Delft maker.",
            },
            "style": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "rejected_candidates",
                "explanation": "Returned style candidates did not match paper context.",
                "curator_message": "Review style candidates manually.",
            },
            # "period" intentionally omitted: composite made no decision for it.
        },
    )

    row = _by_ref(result.envelope, "catalog-row-1")
    # Partial composite write-back: resolved component written, explicitly unresolved
    # component cleared, omitted component preserved untouched.
    assert row.payload["maker_id"] == "GAL:M1"
    assert row.payload["style_id"] is None
    assert row.payload["period_id"] == "GAL:P17"

    row_findings = _findings_by_field(result.envelope, "catalog-row-1")
    # Omitted resolvable source component "period" must not emit a finding on the plain mirror either.
    assert set(row_findings) == {"maker_id", "style_id"}
    assert row_findings["maker_id"][0].status is ValidationFindingStatus.RESOLVED
    assert row_findings["style_id"][0].status is ValidationFindingStatus.OPEN
    assert row_findings["style_id"][0].code == "domain_pack.validator_unresolved"
    assert row_findings["style_id"][0].details["failure_classification"] == "rejected_candidates"

    field_results, _ = domain_envelope_field_validation_results(
        result.envelope,
        envelope_revision=1,
        object_id="catalog-row-1",
        field_keys=["maker_id", "style_id"],
    )
    assert field_results["maker_id"].status is FieldValidationStatus.VALIDATED
    assert field_results["style_id"].status is FieldValidationStatus.UNRESOLVED

    counts = CurationValidationCounts()
    for field_result in field_results.values():
        increment_validation_count(counts, field_result.status)
    assert counts.validated == 1
    assert counts.unresolved == 1


def test_mirror_finding_settlement_isolates_source_mentions_bindings_and_plain_mirrors():
    from src.lib.domain_envelopes.patches import (
        EnvelopeFieldPatch,
        EnvelopeFieldPatchOperation,
        EnvelopeFieldPatchStatus,
        apply_curator_field_patch,
        settle_mirror_findings,
    )
    from src.schemas.domain_envelope import ValidationFindingStatus

    # 1) Plain (non-resolvable) referencing object with materializes_to_field_paths mirror
    # settles cleanly through _follow_mirrors when the source mention is overridden.
    base_meta = _mirrored_metadata()
    loan_def = next(obj for obj in base_meta.object_definitions if obj.object_type == "Loan")
    loan_with_mirror = loan_def.model_copy(
        update={
            "fields": [
                _field(
                    "lender_id",
                    metadata={
                        **_WRITE_BACK,
                        "validation_result_field": "curie",
                        "materializes_to_field_paths": ["lender_id_copy"],
                    },
                ),
                _field("lender_id_copy"),
            ]
        }
    )
    meta_with_loan = base_meta.model_copy(
        update={
            "object_definitions": [
                loan_with_mirror if obj.object_type == "Loan" else obj
                for obj in base_meta.object_definitions
            ]
        }
    )
    mirrored = _mirrored_envelope()
    loan_obj = CuratableObjectEnvelope(
        object_type="Loan",
        object_id="loan-1",
        pending_ref_id="loan-1",
        payload={"lender": "a private collection"},
        object_refs=[ObjectRef(object_id="maker-mention-1", object_type="MakerMention")],
    )
    env_with_loan = mirrored.model_copy(
        update={"extracted_objects": [*mirrored.extracted_objects, loan_obj]}
    )
    unresolved = _materialize(
        env_with_loan,
        meta_with_loan,
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    ).envelope
    assert set(_findings_by_field(unresolved, "loan-1")) == {"lender_id", "lender_id_copy"}
    assert all(
        f.status is ValidationFindingStatus.OPEN
        for findings in _findings_by_field(unresolved, "loan-1").values()
        for f in findings
    )

    patched = apply_curator_field_patch(
        unresolved,
        _loaded(meta_with_loan),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=1,
            object_id="acquisition-1",
            field_path="maker_id",
            before={"maker_id": None, "maker_name": None},
            value={"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=1,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert patched.status is EnvelopeFieldPatchStatus.ACCEPTED, patched.errors
    assert all(
        f.status is ValidationFindingStatus.RESOLVED
        for findings in _findings_by_field(patched.envelope, "loan-1").values()
        for f in findings
    )
    assert _by_ref(patched.envelope, "loan-1").payload["lender_id"] == "GAL:M0007"
    assert _by_ref(patched.envelope, "loan-1").payload["lender_id_copy"] == "GAL:M0007"

    # Clearing also clears both lender_id and its materializes_to_field_paths mirror.
    cleared_loan = apply_curator_field_patch(
        patched.envelope,
        _loaded(meta_with_loan),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=2,
            object_id="acquisition-1",
            field_path="maker_id",
            before={"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
            value={"maker_id": None, "maker_name": None},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=2,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert cleared_loan.status is EnvelopeFieldPatchStatus.ACCEPTED, cleared_loan.errors
    assert _by_ref(cleared_loan.envelope, "loan-1").payload["lender_id"] is None
    assert _by_ref(cleared_loan.envelope, "loan-1").payload["lender_id_copy"] is None

    # Resolved validator materialization also writes both lender_id and lender_id_copy.
    resolved_loan = _materialize(env_with_loan, meta_with_loan, **_RESOLVED)
    assert _by_ref(resolved_loan.envelope, "loan-1").payload["lender_id"] == "GAL:M0042"
    assert _by_ref(resolved_loan.envelope, "loan-1").payload["lender_id_copy"] == "GAL:M0042"

    # 2) Multi-mention isolation: if a referencing object holds findings projected from
    # two different MakerMention sources under the same binding, settling mention-1 leaves
    # mention-2's mirrored findings OPEN.
    mention_2 = _by_ref(unresolved, "maker-mention-1").model_copy(
        update={
            "object_id": "maker-mention-2",
            "pending_ref_id": "maker-mention-2",
            "payload": {
                "mention": {"text": "another workshop"},
                "maker": unresolved_value(
                    "another workshop", identity_keys=("primary_external_id", "maker_name")
                ),
            },
        }
    )
    acq_both = _by_ref(unresolved, "acquisition-1").model_copy(
        update={
            "object_refs": [
                ObjectRef(object_id="maker-mention-1", object_type="MakerMention"),
                ObjectRef(object_id="maker-mention-2", object_type="MakerMention"),
            ]
        }
    )
    mention_2_findings = [
        f.model_copy(
            update={
                "finding_id": f"{f.finding_id}-m2",
                "details": {
                    **f.details,
                    "validation_metadata": {
                        **f.details["validation_metadata"],
                        "target": {
                            **f.details["validation_metadata"]["target"],
                            "object_id": "maker-mention-2",
                            "pending_ref_id": "maker-mention-2",
                        },
                    },
                },
            }
        )
        for f in unresolved.validation_findings
        if f.field_ref is not None
        and f.field_ref.object_ref.object_id == "acquisition-1"
    ]
    multi_env = unresolved.model_copy(
        update={
            "extracted_objects": [
                _by_ref(unresolved, "maker-mention-1"),
                mention_2,
                acq_both,
                _by_ref(unresolved, "loan-1"),
            ],
            "validation_findings": [*unresolved.validation_findings, *mention_2_findings],
        }
    )
    multi_patched = apply_curator_field_patch(
        multi_env,
        _loaded(meta_with_loan),
        EnvelopeFieldPatch(
            envelope_id=multi_env.envelope_id,
            expected_revision=1,
            object_id="maker-mention-1",
            field_path="maker.primary_external_id",
            before={"primary_external_id": None, "maker_name": None},
            value={"primary_external_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=1,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert multi_patched.status is EnvelopeFieldPatchStatus.ACCEPTED, multi_patched.errors
    acq_multi_findings = [
        f
        for f in multi_patched.envelope.validation_findings
        if f.field_ref is not None and f.field_ref.object_ref.object_id == "acquisition-1"
    ]
    statuses_by_source = {
        (f.details["validation_metadata"]["target"]["object_id"], f.field_ref.field_path): f.status
        for f in acq_multi_findings
    }
    assert statuses_by_source[("maker-mention-1", "maker_id")] is ValidationFindingStatus.RESOLVED
    assert statuses_by_source[("maker-mention-1", "maker_name")] is ValidationFindingStatus.RESOLVED
    assert statuses_by_source[("maker-mention-2", "maker_id")] is ValidationFindingStatus.OPEN
    assert statuses_by_source[("maker-mention-2", "maker_name")] is ValidationFindingStatus.OPEN

    # 3) Root value_path == "" isolation: editing a root resolvable value on source does NOT
    # settle mirrored findings owned by a different binding on a nested sub-object (other.curie).
    root_meta = DomainPackMetadata(
        pack_id="gallery.root_iso",
        display_name="Gallery root isolation",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "gallery.root_binding",
                        "display_name": "Root binding",
                        "validator_agent": {"package_id": "gallery.validators", "agent_id": "root"},
                        "applies_to": {
                            "domain_pack_id": "gallery.root_iso",
                            "object_types": ["RootSource"],
                            "field_paths": ["mention"],
                        },
                        "input_fields": {"mention": {"source": "payload", "path": "mention"}},
                        "expected_result_fields": {"curie": "root_id", "name": "root_name"},
                    },
                    {
                        "binding_id": "gallery.nested_binding",
                        "display_name": "Nested binding",
                        "validator_agent": {"package_id": "gallery.validators", "agent_id": "nested"},
                        "applies_to": {
                            "domain_pack_id": "gallery.root_iso",
                            "object_types": ["RootSource"],
                            "field_paths": ["other.mention"],
                        },
                        "input_fields": {"mention": {"source": "payload", "path": "other.mention"}},
                        "expected_result_fields": {"curie": "other.curie"},
                    },
                ],
                "under_development": [],
            }
        },
        model_definitions=[
            DomainPackModelDefinition(
                model_id="RootSourcePayload",
                display_name="Root source payload",
                metadata={"display": {"label": "root_name", "id": "root_id", "mention": "mention"}},
            )
        ],
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="RootSource",
                display_name="Root source",
                model_ref="RootSourcePayload",
                fields=[
                    _field("mention"),
                    _field("root_id", metadata={"editable": True}),
                    _field("root_name", metadata={"editable": True}),
                    _field("other", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("other.mention"),
                    _field("other.curie"),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="MirrorRow",
                display_name="Mirror row",
                fields=[
                    _field("m_root_id", metadata={"validation_result_binding_id": "gallery.root_binding", "validation_result_field": "curie"}),
                    _field("m_other_id", metadata={"validation_result_binding_id": "gallery.nested_binding", "validation_result_field": "curie"}),
                ],
            ),
        ],
    )
    root_registry = DomainPackValidationRegistry.from_domain_pack(_loaded(root_meta))
    from src.schemas.domain_envelope import FieldRef, ValidationFinding, ValidationFindingSeverity

    root_source = CuratableObjectEnvelope(
        object_type="RootSource",
        object_id="root-1",
        payload={
            **unresolved_value("root mention", identity_keys=("root_id", "root_name")),
            "root_id": "GAL:R1",
            "root_name": "Root One",
            "resolution_state": "resolved",
            "lookup_outcome": "curator_override",
            "other": unresolved_value("other mention", identity_keys=("curie",)),
        },
    )
    mirror_row = CuratableObjectEnvelope(
        object_type="MirrorRow",
        object_id="mirror-1",
        payload={},
        object_refs=[ObjectRef(object_id="root-1", object_type="RootSource")],
    )
    root_env = DomainEnvelope(
        envelope_id="root-iso-env",
        domain_pack_id="gallery.root_iso",
        extracted_objects=[root_source, mirror_row],
        validation_findings=[
            ValidationFinding(
                finding_id="f-root",
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="domain_pack.validator_unresolved",
                message="Unresolved root.",
                field_ref=FieldRef(object_ref=mirror_row.to_object_ref(), field_path="m_root_id"),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "gallery.root_binding",
                        "materialized_result_field": "curie",
                        "target": {"object_id": "root-1"},
                    }
                },
            ),
            ValidationFinding(
                finding_id="f-nested",
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="domain_pack.validator_unresolved",
                message="Unresolved nested.",
                field_ref=FieldRef(object_ref=mirror_row.to_object_ref(), field_path="m_other_id"),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "gallery.nested_binding",
                        "materialized_result_field": "curie",
                        "target": {"object_id": "root-1"},
                    }
                },
            ),
        ],
    )
    settled_root = settle_mirror_findings(
        root_env,
        root_source,
        value_path="",
        action="override",
        registry=root_registry,
        actor_id="curator-7",
        picker_binding_id=None,
    )
    by_id = {f.finding_id: f.status for f in settled_root.validation_findings}
    assert by_id["f-root"] is ValidationFindingStatus.RESOLVED
    assert by_id["f-nested"] is ValidationFindingStatus.OPEN


def test_clearing_override_reopens_unresolved_findings_and_clears_scalar_mirrors():
    from src.lib.curation_workspace.validation_runtime import domain_envelope_field_validation_results
    from src.lib.domain_envelopes.patches import (
        EnvelopeFieldPatch,
        EnvelopeFieldPatchOperation,
        EnvelopeFieldPatchStatus,
        apply_curator_field_patch,
    )
    from src.schemas.curation_workspace import FieldValidationStatus
    from src.schemas.domain_envelope import ValidationFindingStatus

    meta = _mirrored_metadata()
    base = _mirrored_envelope()
    loan_obj = CuratableObjectEnvelope(
        object_type="Loan",
        object_id="loan-1",
        pending_ref_id="loan-1",
        payload={"lender": "a private collection"},
        object_refs=[ObjectRef(object_id="maker-mention-1", object_type="MakerMention")],
    )
    env = base.model_copy(update={"extracted_objects": [*base.extracted_objects, loan_obj]})

    # 1) Unresolved (ambiguous) validator run leaves source + mirrors OPEN / AMBIGUOUS.
    unresolved = _materialize(
        env,
        meta,
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    ).envelope

    # 2) Curator overrides through Acquisition -> settles all findings and writes Loan.lender_id.
    overridden = apply_curator_field_patch(
        unresolved,
        _loaded(meta),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=1,
            object_id="acquisition-1",
            field_path="maker_id",
            before={"maker_id": None, "maker_name": None},
            value={"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=1,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert overridden.status is EnvelopeFieldPatchStatus.ACCEPTED, overridden.errors
    assert _by_ref(overridden.envelope, "loan-1").payload["lender_id"] == "GAL:M0007"
    assert all(
        f.status is ValidationFindingStatus.RESOLVED
        for f in overridden.envelope.validation_findings
    )

    # 3) Curator clears the override -> findings reopen to OPEN (AMBIGUOUS, not VALIDATED)
    # and Loan.lender_id is cleared instead of holding stale override text.
    cleared = apply_curator_field_patch(
        overridden.envelope,
        _loaded(meta),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=2,
            object_id="acquisition-1",
            field_path="maker_id",
            before={"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
            value={"maker_id": None, "maker_name": None},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=2,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert cleared.status is EnvelopeFieldPatchStatus.ACCEPTED, cleared.errors
    cleared_acq = _by_ref(cleared.envelope, "acquisition-1")
    cleared_loan = _by_ref(cleared.envelope, "loan-1")
    assert cleared_acq.payload["resolution_state"] == "unresolved"
    assert cleared_acq.payload["maker_id"] is None
    assert cleared_acq.payload["maker_name"] is None
    assert cleared_loan.payload["lender_id"] is None

    for obj_id in ("maker-mention-1", "acquisition-1", "loan-1"):
        obj_findings = _findings_by_field(cleared.envelope, obj_id)
        assert obj_findings
        assert all(
            f.status is ValidationFindingStatus.OPEN
            for findings in obj_findings.values()
            for f in findings
        )

    acq_results, _ = domain_envelope_field_validation_results(
        cleared.envelope,
        envelope_revision=3,
        object_id="acquisition-1",
        field_keys=["maker_id", "maker_name"],
    )
    assert acq_results["maker_id"].status is FieldValidationStatus.AMBIGUOUS
    assert acq_results["maker_name"].status is FieldValidationStatus.AMBIGUOUS
    loan_results, _ = domain_envelope_field_validation_results(
        cleared.envelope,
        envelope_revision=3,
        object_id="loan-1",
        field_keys=["lender_id"],
    )
    assert loan_results["lender_id"].status is FieldValidationStatus.AMBIGUOUS

    # 4) Clearing a pre-existing override (which materialized domain_pack.curator_override)
    # removes those override findings so cleared fields never read as VALIDATED.
    pre_overridden = _materialize(
        overridden.envelope.model_copy(update={"validation_findings": []}),
        meta,
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 0,
                "outcome": "not_found",
            }
        ],
    ).envelope
    assert any(
        f.code == "domain_pack.curator_override" for f in pre_overridden.validation_findings
    )
    cleared_pre = apply_curator_field_patch(
        pre_overridden,
        _loaded(meta),
        EnvelopeFieldPatch(
            envelope_id=pre_overridden.envelope_id,
            expected_revision=2,
            object_id="acquisition-1",
            field_path="maker_id",
            before={"maker_id": "GAL:M0007", "maker_name": "De Porceleyne Fles"},
            value={"maker_id": None, "maker_name": None},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=2,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert cleared_pre.status is EnvelopeFieldPatchStatus.ACCEPTED, cleared_pre.errors
    assert not any(
        f.code == "domain_pack.curator_override" for f in cleared_pre.envelope.validation_findings
    )
    post_clear_results, _ = domain_envelope_field_validation_results(
        cleared_pre.envelope,
        envelope_revision=3,
        object_id="acquisition-1",
        field_keys=["maker_id", "maker_name"],
    )
    assert post_clear_results["maker_id"].status is not FieldValidationStatus.VALIDATED
    assert post_clear_results["maker_name"].status is not FieldValidationStatus.VALIDATED


def test_clearing_one_composite_override_preserves_other_overridden_component():
    from src.lib.domain_envelopes.patches import (
        EnvelopeFieldPatch,
        EnvelopeFieldPatchOperation,
        EnvelopeFieldPatchStatus,
        apply_curator_field_patch,
    )
    from src.schemas.domain_envelope import ValidationFindingStatus

    composite_binding = "gallery.composite_edit"
    metadata = DomainPackMetadata(
        pack_id="gallery.composite_edit",
        display_name="Gallery composite edit",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": composite_binding,
                        "display_name": "Composite edit lookup",
                        "validator_agent": {"package_id": "gallery.validators", "agent_id": "composite"},
                        "applies_to": {
                            "domain_pack_id": "gallery.composite_edit",
                            "object_types": ["WorkMention"],
                            "field_paths": ["mention.text"],
                        },
                        "input_fields": {"mention": {"source": "payload", "path": "mention.text"}},
                        "expected_result_fields": {
                            "maker_curie": "maker.curie",
                            "style_curie": "style.curie",
                        },
                        "required": True,
                        "blocking": True,
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="WorkMention",
                display_name="Work mention",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field("mention.text"),
                    _field("maker", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("maker.curie", metadata={"editable": True}),
                    _field("style", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("style.curie", metadata={"editable": True}),
                ],
            ),
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="composite-edit-env",
        domain_pack_id="gallery.composite_edit",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="WorkMention",
                object_id="work-1",
                pending_ref_id="work-1",
                payload={
                    "mention": {"text": "Delft blue vase"},
                    "maker": unresolved_value("Delft", identity_keys=("curie",)),
                    "style": unresolved_value("baroque", identity_keys=("curie",)),
                },
            ),
        ],
    )
    unresolved = _materialize(
        envelope,
        metadata,
        status="unresolved",
        field_resolutions={
            "maker": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "ambiguous",
                "explanation": "Ambiguous maker.",
            },
            "style": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "ambiguous",
                "explanation": "Ambiguous style.",
            },
        },
    ).envelope

    # Override both maker and style.
    overridden_maker = apply_curator_field_patch(
        unresolved,
        _loaded(metadata),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=1,
            object_id="work-1",
            field_path="maker.curie",
            before={"curie": None},
            value={"curie": "GAL:M1"},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=1,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert overridden_maker.status is EnvelopeFieldPatchStatus.ACCEPTED, overridden_maker.errors
    overridden_both = apply_curator_field_patch(
        overridden_maker.envelope,
        _loaded(metadata),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=2,
            object_id="work-1",
            field_path="style.curie",
            before={"curie": None},
            value={"curie": "GAL:S1"},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=2,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert overridden_both.status is EnvelopeFieldPatchStatus.ACCEPTED, overridden_both.errors
    assert all(
        f.status is ValidationFindingStatus.RESOLVED
        for f in overridden_both.envelope.validation_findings
    )

    # Clear ONLY maker -> maker.curie reopens while style.curie stays RESOLVED!
    cleared_maker = apply_curator_field_patch(
        overridden_both.envelope,
        _loaded(metadata),
        EnvelopeFieldPatch(
            envelope_id=unresolved.envelope_id,
            expected_revision=3,
            object_id="work-1",
            field_path="maker.curie",
            before={"curie": "GAL:M1"},
            value={"curie": None},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=3,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert cleared_maker.status is EnvelopeFieldPatchStatus.ACCEPTED, cleared_maker.errors
    by_field = _findings_by_field(cleared_maker.envelope, "work-1")
    assert by_field["maker.curie"][0].status is ValidationFindingStatus.OPEN
    assert by_field["style.curie"][0].status is ValidationFindingStatus.RESOLVED


def test_composite_edge_cases_omitted_only_row_existing_ref_and_per_component_override():
    from src.lib.domain_packs.resolvable_values import apply_curator_identity, resolved_value

    composite_binding = "gallery.composite_edges"
    wb = {"validation_result_binding_id": composite_binding}
    metadata = DomainPackMetadata(
        pack_id="gallery.composite_edges",
        display_name="Gallery composite edges",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": composite_binding,
                        "display_name": "Composite edges lookup",
                        "validator_agent": {"package_id": "gallery.validators", "agent_id": "composite"},
                        "applies_to": {
                            "domain_pack_id": "gallery.composite_edges",
                            "object_types": ["WorkMention"],
                            "field_paths": ["mention.text"],
                        },
                        "input_fields": {"mention": {"source": "payload", "path": "mention.text"}},
                        "expected_result_fields": {
                            "maker_curie": "maker.curie",
                            "style_curie": "style.curie",
                            "period_curie": "period.curie",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="WorkMention",
                display_name="Work mention",
                metadata={"object_role": "metadata_only"},
                fields=[
                    _field("mention.text"),
                    _field("maker", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("maker.curie"),
                    _field("style", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("style.curie"),
                    _field("period", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("period.curie"),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="Maker",
                display_name="Maker",
                metadata={"object_role": "validated_reference"},
                fields=[_field("curie", required=True)],
            ),
            # Mirrors ONLY the omitted "period" component.
            DomainPackObjectDefinition(
                object_type="PeriodOnlyRow",
                display_name="Period only row",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field("period_id", metadata={**wb, "validation_result_field": "period_curie"}),
                ],
            ),
            # Mirrors maker (resolved) + period (omitted) AND holds an existing Maker object_ref.
            DomainPackObjectDefinition(
                object_type="PartialRefRow",
                display_name="Partial ref row",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field("maker_ref", DomainPackFieldType.OBJECT_REF, object_type_ref="Maker", metadata=wb),
                    _field("maker_id", metadata={**wb, "validation_result_field": "maker_curie"}),
                    _field("period_id", metadata={**wb, "validation_result_field": "period_curie"}),
                ],
            ),
            # Multi-component resolvable mirror with separate maker, style, and period containers.
            DomainPackObjectDefinition(
                object_type="MultiMirrorRow",
                display_name="Multi mirror row",
                metadata={"object_role": "curatable_unit"},
                fields=[
                    _field("maker", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("maker.curie", metadata={**wb, "validation_result_field": "maker_curie"}),
                    _field("style", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("style.curie", metadata={**wb, "validation_result_field": "style_curie"}),
                    _field("period", DomainPackFieldType.OBJECT, metadata={"display": {"id": "curie", "mention": "mention"}}),
                    _field("period.curie", metadata={**wb, "validation_result_field": "period_curie"}),
                ],
            ),
        ],
    )

    # 1) Omitted-only row preserves its prior value AND partial ref row with existing Maker
    # ref does not raise KeyError on omitted target_keys.
    existing_maker = CuratableObjectEnvelope(
        object_type="Maker",
        object_id="validated-reference:Maker:existing",
        payload={"curie": "GAL:M1"},
    )
    mention_ref = ObjectRef(pending_ref_id="work-mention-1", object_type="WorkMention")
    envelope_partial = DomainEnvelope(
        envelope_id="composite-partial-ref",
        domain_pack_id="gallery.composite_edges",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="WorkMention",
                pending_ref_id="work-mention-1",
                payload={
                    "mention": {"text": "Delft blue vase"},
                    "maker": unresolved_value("Delft", identity_keys=("curie",)),
                    "style": unresolved_value("baroque", identity_keys=("curie",)),
                    "period": unresolved_value("17th c.", identity_keys=("curie",)),
                },
            ),
            existing_maker,
            CuratableObjectEnvelope(
                object_type="PeriodOnlyRow",
                pending_ref_id="period-only-1",
                payload={"period_id": "GAL:P17"},
                object_refs=[mention_ref],
            ),
            CuratableObjectEnvelope(
                object_type="PartialRefRow",
                pending_ref_id="partial-ref-1",
                payload={"period_id": "GAL:P17"},
                object_refs=[mention_ref, existing_maker.to_object_ref()],
            ),
        ],
    )
    partial_result = _materialize(
        envelope_partial,
        metadata,
        status="resolved",
        resolved_values={"maker_curie": "GAL:M1"},
        field_resolutions={
            "maker": {
                "status": "resolved",
                "resolved_values": {"maker_curie": "GAL:M1"},
                "lookup_outcome": "matched",
                "explanation": "Matched Delft maker.",
            },
            # "period" intentionally omitted.
        },
    )
    assert _by_ref(partial_result.envelope, "period-only-1").payload["period_id"] == "GAL:P17"
    partial_row = _by_ref(partial_result.envelope, "partial-ref-1")
    assert partial_row.payload["maker_id"] == "GAL:M1"
    assert partial_row.payload["period_id"] == "GAL:P17"
    assert existing_maker.to_object_ref() in partial_row.object_refs

    # 2) Multi-component resolvable mirror respects curator override on maker while
    # preserving distinct unresolved outcomes & explanations on style and period.
    overridden_maker = unresolved_value("Delft", identity_keys=("curie",))
    apply_curator_identity(
        overridden_maker,
        {"curie": "GAL:M99"},
        identity_keys=("curie",),
        id_key="curie",
        label_key=None,
        actor_id="curator-1",
        actor_display_name="Curator One",
        at="2026-09-24T00:00:00Z",
    )
    envelope_multi = DomainEnvelope(
        envelope_id="composite-multi-mirror",
        domain_pack_id="gallery.composite_edges",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="WorkMention",
                pending_ref_id="work-mention-1",
                payload={
                    "mention": {"text": "Delft blue vase"},
                    "maker": overridden_maker,
                    "style": unresolved_value("baroque", identity_keys=("curie",)),
                    "period": unresolved_value("17th c.", identity_keys=("curie",)),
                },
            ),
            CuratableObjectEnvelope(
                object_type="MultiMirrorRow",
                pending_ref_id="multi-mirror-1",
                payload={
                    "maker": unresolved_value("Delft", identity_keys=("curie",)),
                    "style": resolved_value("baroque", {"curie": "GAL:OLD_STYLE"}),
                    "period": resolved_value("17th c.", {"curie": "GAL:OLD_PERIOD"}),
                },
                object_refs=[mention_ref],
            ),
        ],
    )
    multi_result = _materialize(
        envelope_multi,
        metadata,
        status="unresolved",
        resolved_values={},
        field_resolutions={
            "maker": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "not_found",
                "explanation": "Maker not found.",
            },
            "style": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "rejected_candidates",
                "explanation": "Style candidates rejected.",
            },
            "period": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "ambiguous",
                "explanation": "Period candidates ambiguous.",
            },
        },
    )
    multi_row = _by_ref(multi_result.envelope, "multi-mirror-1")
    assert multi_row.payload["maker"]["curie"] == "GAL:M99"
    assert multi_row.payload["maker"]["resolution_state"] == "resolved"
    assert multi_row.payload["maker"]["lookup_outcome"] == "curator_override"
    assert multi_row.payload["maker"]["curator_override"]["actor_id"] == "curator-1"
    assert multi_row.payload["style"]["curie"] is None
    assert multi_row.payload["style"]["resolution_state"] == "unresolved"
    assert multi_row.payload["style"]["lookup_outcome"] == "rejected_candidates"
    assert multi_row.payload["style"]["validator_explanation"] == "Style candidates rejected."
    assert multi_row.payload["period"]["curie"] is None
    assert multi_row.payload["period"]["resolution_state"] == "unresolved"
    assert multi_row.payload["period"]["lookup_outcome"] == "ambiguous"
    assert multi_row.payload["period"]["validator_explanation"] == "Period candidates ambiguous."

    # 3) Missing component explanation/curator_message must NOT inherit overall validator text.
    missing_text_result = _materialize(
        envelope_multi,
        metadata,
        status="unresolved",
        resolved_values={},
        explanation="Overall composite summary text.",
        curator_message="Overall composite curator message.",
        field_resolutions={
            "style": {
                "status": "unresolved",
                "resolved_values": {},
                "lookup_outcome": "rejected_candidates",
                "explanation": None,
                "curator_message": None,
            },
        },
    )
    missing_text_style = _by_ref(missing_text_result.envelope, "multi-mirror-1").payload["style"]
    assert missing_text_style["lookup_outcome"] == "rejected_candidates"
    assert missing_text_style.get("validator_explanation") is None
    assert missing_text_style.get("validator_curator_message") is None

    # 4) Post-validation curator override of one component (style) on a multi-component
    # source object mirrors ONLY style onto MultiMirrorRow and settles ONLY style's finding,
    # leaving maker and period untouched.
    from src.lib.domain_envelopes.patches import (
        EnvelopeFieldPatch,
        EnvelopeFieldPatchOperation,
        EnvelopeFieldPatchStatus,
        apply_curator_field_patch,
    )
    from src.schemas.domain_envelope import ValidationFindingStatus

    editable_meta = metadata.model_copy(
        update={
            "object_definitions": [
                obj.model_copy(
                    update={
                        "fields": [
                            f.model_copy(update={"metadata": {**f.metadata, "editable": True}})
                            if f.field_path in {"maker.curie", "style.curie", "period.curie"}
                            else f
                            for f in obj.fields
                        ]
                    }
                )
                if obj.object_type == "WorkMention"
                else obj
                for obj in metadata.object_definitions
            ]
        }
    )
    multi_with_ids = multi_result.envelope.model_copy(
        update={
            "extracted_objects": [
                obj.model_copy(update={"object_id": obj.pending_ref_id})
                for obj in multi_result.envelope.extracted_objects
            ]
        }
    )
    override_style = apply_curator_field_patch(
        multi_with_ids,
        _loaded(editable_meta),
        EnvelopeFieldPatch(
            envelope_id=multi_with_ids.envelope_id,
            expected_revision=1,
            object_id="work-mention-1",
            field_path="style.curie",
            before={"curie": None},
            value={"curie": "GAL:S99"},
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        ),
        current_revision=1,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert override_style.status is EnvelopeFieldPatchStatus.ACCEPTED, override_style.errors
    updated_multi_row = _by_ref(override_style.envelope, "multi-mirror-1")
    assert updated_multi_row.payload["style"]["curie"] == "GAL:S99"
    assert updated_multi_row.payload["style"]["resolution_state"] == "resolved"
    assert updated_multi_row.payload["style"]["lookup_outcome"] == "curator_override"
    # Sibling components maker and period remain untouched.
    assert updated_multi_row.payload["maker"]["curie"] == "GAL:M99"
    assert updated_multi_row.payload["maker"]["curator_override"]["actor_id"] == "curator-1"
    assert updated_multi_row.payload["period"]["curie"] is None
    assert updated_multi_row.payload["period"]["lookup_outcome"] == "ambiguous"

    mirror_findings = _findings_by_field(override_style.envelope, "multi-mirror-1")
    assert mirror_findings["style.curie"][0].status is ValidationFindingStatus.RESOLVED
    assert mirror_findings["period.curie"][0].status is ValidationFindingStatus.OPEN


def test_expanded_resolvable_sub_container_mirror_updates_resolution_state():
    from src.lib.domain_packs.resolvable_values import resolved_value

    base_meta = _metadata()
    loan_def = next(obj for obj in base_meta.object_definitions if obj.object_type == "Loan")
    loan_with_resolvable_copy = loan_def.model_copy(
        update={
            "fields": [
                _field(
                    "lender_id",
                    metadata={
                        **_WRITE_BACK,
                        "validation_result_field": "curie",
                        "materializes_to_field_paths": ["copy.curie"],
                    },
                ),
                _field(
                    "copy",
                    DomainPackFieldType.OBJECT,
                    metadata={"display": {"id": "curie", "mention": "mention"}},
                ),
                _field("copy.curie"),
            ]
        }
    )
    meta = base_meta.model_copy(
        update={
            "object_definitions": [
                loan_with_resolvable_copy if obj.object_type == "Loan" else obj
                for obj in base_meta.object_definitions
            ]
        }
    )
    base_env = _envelope()
    env = base_env.model_copy(
        update={
            "extracted_objects": [
                obj.model_copy(
                    update={
                        "payload": {
                            **obj.payload,
                            "copy": unresolved_value("the Delft workshop", identity_keys=("curie",)),
                        }
                    }
                )
                if obj.pending_ref_id == "loan-1"
                else obj
                for obj in base_env.extracted_objects
            ]
        }
    )

    resolved = _materialize(env, meta, **_RESOLVED)
    resolved_copy = _by_ref(resolved.envelope, "loan-1").payload["copy"]
    assert resolved_copy["curie"] == "GAL:M0042"
    assert resolved_copy["resolution_state"] == "resolved"
    assert resolved_copy["lookup_outcome"] == "matched"

    # A subsequent unresolved result updates copy.resolution_state to unresolved (never leaving
    # curie=None with resolution_state="resolved").
    unresolved = _materialize(
        resolved.envelope,
        meta,
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 2,
                "outcome": "ambiguous",
            }
        ],
    )
    unresolved_copy = _by_ref(unresolved.envelope, "loan-1").payload["copy"]
    assert unresolved_copy["curie"] is None
    assert unresolved_copy["resolution_state"] == "unresolved"
    assert unresolved_copy["lookup_outcome"] == "ambiguous"
    assert _by_ref(unresolved.envelope, "loan-1").payload["lender_id"] is None

    # Also verify a previously resolved copy without lender_id set transitions cleanly.
    stale_env = base_env.model_copy(
        update={
            "extracted_objects": [
                obj.model_copy(
                    update={
                        "payload": {
                            **obj.payload,
                            "copy": resolved_value("the Delft workshop", {"curie": "GAL:OLD"}),
                        }
                    }
                )
                if obj.pending_ref_id == "loan-1"
                else obj
                for obj in base_env.extracted_objects
            ]
        }
    )
    overruled = _materialize(
        stale_env,
        meta,
        status="unresolved",
        lookup_attempts=[
            {
                "provider": "fixture_lookup",
                "method": "maker_search",
                "query": {"mention": "the Delft workshop"},
                "result_count": 0,
                "outcome": "not_found",
            }
        ],
    )
    overruled_copy = _by_ref(overruled.envelope, "loan-1").payload["copy"]
    assert overruled_copy["curie"] is None
    assert overruled_copy["resolution_state"] == "unresolved"
    assert overruled_copy["lookup_outcome"] == "not_found"
