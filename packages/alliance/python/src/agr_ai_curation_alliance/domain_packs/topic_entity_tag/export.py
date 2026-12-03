"""Download the reviewed topic-tag record and its evidence."""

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
from src.schemas.curation_workspace import CurationExportPayloadContext, SubmissionMode
from src.schemas.domain_envelope import DefinitionState


class TopicTagExportAdapter(JsonBundleExportAdapter):
    workspace_download_formats = {
        DEFAULT_JSON_BUNDLE_TARGET_KEY: "JSON",
        "topic_entity_tag_tsv": "TSV",
    }
    # Plain review records retain the tagged definition as saved in the envelope.
    export_object_states = (DefinitionState.STABLE, DefinitionState.IN_DEVELOPMENT)

    def __init__(self, *, adapter_key: str) -> None:
        super().__init__(adapter_key=adapter_key)
        self.supported_target_keys = tuple(self.workspace_download_formats)
        self.supported_submission_modes = (SubmissionMode.EXPORT,)

    def build_export_bundle(
        self,
        *,
        mode: SubmissionMode,
        target_key: str,
        export_context: CurationExportPayloadContext,
    ) -> ExportBundleArtifact:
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
