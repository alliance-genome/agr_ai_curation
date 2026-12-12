"""Download or prepare direct-submit payloads for reviewed topic-tag records."""

from __future__ import annotations

from collections.abc import Mapping
import csv
import io
import json
from typing import Any

from src.lib.curation_workspace.export_adapters.base import ExportBundleArtifact
from src.lib.curation_workspace.export_adapters.json_bundle import (
    DEFAULT_JSON_BUNDLE_TARGET_KEY,
    JsonBundleExportAdapter,
)
from src.lib.document_files.historical_evidence import display_evidence_record
from src.lib.domain_packs.evidence_snapshot import EvidenceSnapshot
from src.schemas.curation_workspace import (
    CurationExportPayloadContext,
    SubmissionConfirmationField,
    SubmissionConfirmationGroup,
    SubmissionConfirmationSummary,
    SubmissionMode,
    SubmissionPayloadContract,
    SubmissionTargetKey,
)
from src.schemas.domain_envelope import DefinitionState

from .constants import (
    TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
    TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
)


class TopicTagExportAdapter(JsonBundleExportAdapter):
    workspace_download_formats = {
        DEFAULT_JSON_BUNDLE_TARGET_KEY: "JSON",
        "topic_entity_tag_tsv": "TSV",
    }
    direct_submit_target_keys = (TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,)
    # Plain review records retain the tagged definition as saved in the envelope.
    export_object_states = (DefinitionState.STABLE, DefinitionState.IN_DEVELOPMENT)

    def __init__(self, *, adapter_key: str) -> None:
        super().__init__(adapter_key=adapter_key)
        self.supported_target_keys = (
            *self.workspace_download_formats,
            *self.direct_submit_target_keys,
        )
        self.supported_submission_modes = (
            SubmissionMode.PREVIEW,
            SubmissionMode.EXPORT,
            SubmissionMode.DIRECT_SUBMIT,
        )

    def _validate_submission_request(
        self,
        *,
        mode: SubmissionMode,
        target_key: SubmissionTargetKey,
    ) -> None:
        super()._validate_submission_request(mode=mode, target_key=target_key)
        if mode == SubmissionMode.EXPORT and target_key not in self.workspace_download_formats:
            supported_exports = ", ".join(self.workspace_download_formats)
            raise ValueError(
                f"Export adapter '{self.adapter_key}' does not support export target "
                f"'{target_key}'. Supported export targets: {supported_exports}"
            )
        if (
            mode == SubmissionMode.DIRECT_SUBMIT
            and target_key not in self.direct_submit_target_keys
        ):
            supported_direct = ", ".join(self.direct_submit_target_keys)
            raise ValueError(
                f"Export adapter '{self.adapter_key}' does not support direct-submit "
                f"target '{target_key}'. Supported direct-submit targets: {supported_direct}"
            )

    def build_export_bundle(
        self,
        *,
        mode: SubmissionMode,
        target_key: str,
        export_context: CurationExportPayloadContext,
    ) -> ExportBundleArtifact:
        if target_key == TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY:
            return self._build_abc_validate_bundle(
                target_key=target_key,
                export_context=export_context,
            )

        # An envelope can retain evidence collected for proposals the curator did
        # not accept. Scope both files to the exact links on the published tags.
        export_context = export_context.model_copy(deep=True)
        evidence_by_envelope = _select_tag_evidence(export_context)
        if target_key == DEFAULT_JSON_BUNDLE_TARGET_KEY:
            for candidate in export_context.domain_envelope_candidates:
                # These display fields describe the row at materialization. The
                # published object supplies the values and evidence links now.
                candidate.pop("display_label", None)
                candidate.pop("secondary_label", None)
                if "metadata" in candidate:
                    candidate["metadata"].pop("candidate_metadata", None)
            return super().build_export_bundle(
                mode=mode, target_key=target_key, export_context=export_context
            )

        output = io.StringIO(newline="")
        writer = csv.writer(output, dialect="excel-tab")
        writer.writerow(("topic", "mod", "negated", "note", "rationale", "evidence"))
        for draft_candidate in export_context.candidates:
            fields = {
                field.field_key: field.value for field in draft_candidate.draft.fields
            }
            evidence = [
                anchor.model_dump(mode="json")
                for anchor in draft_candidate.evidence_anchors
            ]
            writer.writerow(_tag_row(fields, evidence))

        for candidate in export_context.domain_envelope_candidates:
            records = evidence_by_envelope[candidate["envelope_id"]]
            evidence = [
                records[key] for key in candidate["object"]["evidence_record_ids"]
            ]
            writer.writerow(_tag_row(candidate["payload"], evidence))

        return ExportBundleArtifact(
            payload_text=output.getvalue(),
            content_type="text/tab-separated-values",
            filename=f"{self.adapter_key}-{export_context.session_id}.tsv",
        )

    def build_confirmation_summary(
        self, *, payload: SubmissionPayloadContract, submission_state: Mapping[str, Any]
    ) -> SubmissionConfirmationSummary:
        body = payload.payload_json
        if not isinstance(body, dict):
            raise ValueError("Expected a topic tag submission object")
        reference = body["reference_curie"]
        reference_field = SubmissionConfirmationField(
            label="Reference CURIE",
            value=reference if reference is not None else "Not linked",
            appearance="identifier" if reference is not None else "warning",
        )
        groups = [SubmissionConfirmationGroup(fields=[reference_field])]
        tags = body["tags"]
        for index, tag in enumerate(tags, start=1):
            groups.append(SubmissionConfirmationGroup(
                heading=f"Tag {index}" if len(tags) > 1 else None,
                fields=_confirmation_fields(tag),
            ))
        return SubmissionConfirmationSummary(
            groups=groups,
            ready_context="In corpus" if submission_state.get("in_corpus") is True else None,
        )

    def _build_abc_validate_bundle(
        self,
        *,
        target_key: str,
        export_context: CurationExportPayloadContext,
    ) -> ExportBundleArtifact:
        raw_reference = (
            export_context.document.reference_curie
            if export_context.document is not None
            else None
        )
        reference_curie = (
            raw_reference.strip()
            if isinstance(raw_reference, str) and raw_reference.strip()
            else None
        )

        tags: list[dict[str, Any]] = []
        for draft_candidate in export_context.candidates:
            fields = {
                field.field_key: field.value for field in draft_candidate.draft.fields
            }
            tags.append(_abc_validate_tag_fields(fields))
        for candidate in export_context.domain_envelope_candidates:
            raw_fields = candidate.get("payload")
            fields = raw_fields if isinstance(raw_fields, Mapping) else {}
            tags.append(_abc_validate_tag_fields(fields))

        payload_json: dict[str, Any] = {
            "schema_version": 1,
            "bundle_type": TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
            "adapter_key": self.adapter_key,
            "target_key": target_key,
            "session_id": export_context.session_id,
            "reference_curie": reference_curie,
            "tags": tags,
        }
        return ExportBundleArtifact(
            payload_json=payload_json,
            payload_text=json.dumps(payload_json, indent=2, sort_keys=True),
            content_type="application/json",
        )


def _confirmation_fields(tag: Mapping[str, Any]) -> list[SubmissionConfirmationField]:
    fields = []
    for key, label in (("topic", "Topic"), ("mod_abbreviation", "MOD")):
        value = tag[key]
        fields.append(SubmissionConfirmationField(
            label=label,
            value=value.strip() if isinstance(value, str) and value.strip() else "—",
            appearance="identifier",
        ))
    negated = tag["negated"]
    if negated is True:
        verdict = SubmissionConfirmationField(label="Verdict", value="No data (negated)", appearance="warning")
    elif negated is False:
        verdict = SubmissionConfirmationField(label="Verdict", value="Has data", appearance="success")
    else:
        verdict = SubmissionConfirmationField(label="Verdict", value="—")
    fields.append(verdict)
    note = tag.get("note")
    if isinstance(note, str):
        fields.append(SubmissionConfirmationField(label="Note", value=note))
    return fields


def _abc_validate_tag_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Project only ABC /topic_entity_tag/validate fields, omitting blank notes."""

    tag: dict[str, Any] = {
        "topic": fields.get("topic"),
        "mod_abbreviation": fields.get("mod_abbreviation"),
        "negated": fields.get("negated"),
    }
    if isinstance(tag["topic"], str):
        tag["topic"] = tag["topic"].strip()
    if isinstance(tag["mod_abbreviation"], str):
        tag["mod_abbreviation"] = tag["mod_abbreviation"].strip().upper()
    raw_note = fields.get("note")
    if isinstance(raw_note, str):
        stripped_note = raw_note.strip()
        if stripped_note:
            tag["note"] = stripped_note
    elif raw_note is not None:
        tag["note"] = raw_note
    return tag


def _select_tag_evidence(context: CurationExportPayloadContext) -> dict:
    """Project evidence links and their relative metadata paths in the export copy."""
    evidence_by_envelope = {}
    positions_by_envelope = {}
    for envelope in context.domain_envelopes:
        objects = envelope["extracted_objects"]
        sources = EvidenceSnapshot.from_payload(envelope, objects)
        selected = {}
        for obj in objects:
            for identity in obj["evidence_record_ids"]:
                record, problem = sources.resolve(identity)
                if record is None:
                    raise ValueError(
                        f"Topic tag evidence is {problem} in its reviewed envelope"
                    )
                selected[identity] = display_evidence_record(
                    record, context.historical_text_document_id, sources=sources
                )

        metadata = envelope["metadata"]
        metadata.pop("evidence_records", None)
        namespace = metadata.get("extraction_metadata", metadata)
        namespace["evidence_records"] = list(selected.values())
        positions = {identity: index for index, identity in enumerate(selected)}
        for obj in objects:
            _set_evidence_links(obj, positions)
        evidence_by_envelope[envelope["envelope_id"]] = selected
        positions_by_envelope[envelope["envelope_id"]] = positions

    for candidate in context.domain_envelope_candidates:
        _set_evidence_links(
            candidate["object"], positions_by_envelope[candidate["envelope_id"]]
        )
    return evidence_by_envelope


def _set_evidence_links(obj: dict, positions: dict[str, int]) -> None:
    obj["metadata_refs"] = [
        ref
        for ref in obj.get("metadata_refs", [])
        if ref.get("role") != "verified_evidence"
    ] + [
        {
            "role": "verified_evidence",
            "metadata_path": f"evidence_records[{positions[identity]}]",
        }
        for identity in obj["evidence_record_ids"]
    ]


def _tag_row(fields: dict[str, Any], evidence: list[dict[str, Any]]) -> tuple:
    if not isinstance(fields.get("negated"), bool):
        raise ValueError("Topic tag requires a boolean negated field")
    try:
        return (
            fields["topic"],
            fields["mod_abbreviation"],
            json.dumps(fields["negated"]),
            fields.get("note"),
            fields["rationale"],
            json.dumps(evidence, ensure_ascii=False, sort_keys=True),
        )
    except KeyError as exc:
        raise ValueError(f"Topic tag is missing required field {exc}") from exc
