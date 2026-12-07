"""File provenance is structural, even when a domain uses the same field names."""

from uuid import uuid4

from src.lib.curation_workspace.removed_file_gate import quoted_file_ids
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope


def test_only_record_and_fragment_sources_contribute_paper_files():
    current, fragment, previous, previous_fragment, domain_file = (str(uuid4()) for _ in range(5))
    record = {
        "evidence_record_id": "ev-1",
        "file_id": current,
        "source_fragments": [{"file_id": fragment}],
        "evidence_revision_history": [{
            "previous_source": {"file_id": previous, "source_fragments": [{"file_id": previous_fragment}]},
        }],
    }
    envelope = DomainEnvelope(
        envelope_id="example-result",
        domain_pack_id="example",
        metadata={"file_id": domain_file, "extraction_metadata": {"evidence_records": [record]}},
        extracted_objects=[CuratableObjectEnvelope(
            object_id="example-object",
            object_type="Example",
            payload={"file_id": domain_file, "attachments": [{"evidence_records": [{"file_id": domain_file}]}]},
            metadata={"file_id": domain_file},
        )],
    )

    assert quoted_file_ids(envelope.model_dump(mode="json")) == {current, fragment, previous, previous_fragment}
