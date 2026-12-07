"""Unit tests for document reference resolution, serialization, and import guards (KANBAN-2241)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.lib.curation_workspace.document_reference import (
    _has_imported_reference,
    build_document_reference_link_summary,
    effective_document_reference,
    provider_supplement_count,
)
from src.lib.curation_workspace.session_serializers import _document_ref, _session_document_ref
from src.schemas.curation_workspace import CurationDocumentReferenceSource


def _document(
    *,
    imported_id=None,
    imported_curie=None,
    source_external_ids=None,
    source_md5=None,
    linked_curie=None,
    linked_title=None,
    linked_external_ids=None,
    linked_provider="abc",
    linked_at=None,
):
    main_file = SimpleNamespace(
        id=uuid4(),
        role="main",
        status="ready",
        display_name="uploaded.pdf",
        display_mode="local_pdf",
        page_count=5,
        file_size=1024,
        tab_order=0,
        source_md5=source_md5,
        source_markdown_path=None,
        file_path="owner/uploaded.pdf",
    )
    reference_link = (
        SimpleNamespace(
            provider=linked_provider,
            reference_curie=linked_curie,
            reference_title=linked_title,
            external_ids=linked_external_ids,
            linked_at=linked_at or datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc),
        )
        if linked_curie is not None
        else None
    )
    return SimpleNamespace(
        id=uuid4(),
        title="Uploaded Paper",
        filename="uploaded.pdf",
        files=[main_file],
        main_file_or_none=main_file,
        source_provider_reference_id=imported_id,
        source_provider_reference_curie=imported_curie,
        source_external_ids=source_external_ids,
        reference_link=reference_link,
    )


def test_a_document_with_neither_has_no_reference():
    assert effective_document_reference(_document()) is None


def test_an_imported_reference_is_reported_as_imported():
    reference = effective_document_reference(_document(imported_curie="SOURCE:1"))

    assert reference.curie == "SOURCE:1"
    assert reference.source is CurationDocumentReferenceSource.IMPORTED


def test_a_curator_link_is_reported_as_a_link():
    reference = effective_document_reference(_document(linked_curie="SOURCE:2"))

    assert reference.curie == "SOURCE:2"
    assert reference.source is CurationDocumentReferenceSource.CURATOR_LINK


@pytest.mark.parametrize("imported_curie", [None, ""])
def test_an_import_with_only_a_reference_id_has_no_curie_to_offer(imported_curie):
    assert effective_document_reference(
        _document(imported_id="11", imported_curie=imported_curie)
    ) is None


def test_has_imported_reference_blocks_imported_and_md5_auto_matched_documents():
    assert _has_imported_reference(_document()) is False
    assert _has_imported_reference(_document(imported_curie="AGR:1")) is True
    assert _has_imported_reference(_document(imported_id="123")) is True
    assert _has_imported_reference(_document(source_md5="d41d8cd98f00b204e9800998ecf8427e")) is True


def test_build_document_reference_link_summary_returns_none_when_unlinked():
    assert build_document_reference_link_summary(_document()) is None
    assert build_document_reference_link_summary(SimpleNamespace()) is None


def test_build_document_reference_link_summary_sanitizes_external_ids():
    linked_at = datetime(2026, 12, 4, 2, 30, tzinfo=timezone.utc)
    doc = _document(
        linked_curie="AGR:AGR-Reference-000001",
        linked_title="Example Paper",
        linked_external_ids={
            "pmid": "12345678",
            "doi": "10.1000/example",
            "access_token": "secret-should-be-dropped",
        },
        linked_at=linked_at,
    )

    summary = build_document_reference_link_summary(doc)

    assert summary == {
        "provider": "abc",
        "reference_curie": "AGR:AGR-Reference-000001",
        "reference_source": "curator_link",
        "reference_title": "Example Paper",
        "external_ids": {"pmid": "12345678", "doi": "10.1000/example"},
        "linked_at": linked_at.isoformat(),
        "provider_supplement_count": 0,
    }


def test_provider_supplement_count_counts_only_live_provider_supplements():
    doc = _document(linked_curie="AGR:AGR-Reference-000003")
    doc.files.extend([
        SimpleNamespace(
            id=uuid4(),
            role="supplement",
            status="ready",
            display_name="abc-table.xlsx",
            display_mode="text",
            page_count=None,
            tab_order=1,
            source_provider_source_file_id="20",
            source_provider_converted_artifact_id="21",
            source_provider_pdf_artifact_id=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            role="supplement",
            status="pending",
            display_name="abc-pdf.pdf",
            display_mode="local_pdf",
            page_count=2,
            tab_order=2,
            source_provider_source_file_id="30",
            source_provider_converted_artifact_id="31",
            source_provider_pdf_artifact_id="30",
        ),
        SimpleNamespace(
            id=uuid4(),
            role="supplement",
            status="ready",
            display_name="local-only.csv",
            display_mode="text",
            page_count=None,
            tab_order=3,
            source_provider_source_file_id=None,
            source_provider_converted_artifact_id=None,
            source_provider_pdf_artifact_id=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            role="supplement",
            status="ready",
            display_name="local-converted-saved-to-abc.csv",
            display_mode="text",
            page_count=None,
            tab_order=4,
            source_provider_source_file_id="25",
            source_provider_converted_artifact_id=None,
            source_provider_pdf_artifact_id=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            role="supplement",
            status="failed",
            display_name="failed-abc.xlsx",
            display_mode="text",
            page_count=None,
            tab_order=5,
            source_provider_source_file_id="40",
            source_provider_converted_artifact_id="41",
            source_provider_pdf_artifact_id=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            role="supplement",
            status="removed",
            display_name="removed-abc.xlsx",
            display_mode="text",
            page_count=None,
            tab_order=6,
            source_provider_source_file_id="50",
            source_provider_converted_artifact_id="51",
            source_provider_pdf_artifact_id=None,
        ),
    ])

    assert provider_supplement_count(doc) == 2
    assert build_document_reference_link_summary(doc)["provider_supplement_count"] == 2
    session_ref = _session_document_ref(doc)
    assert session_ref.provider_supplement_count == 2
    # Main uploaded file remains non-imported even with provider supplements attached.
    assert _has_imported_reference(doc) is False


def test_session_document_ref_falls_back_to_reference_link_external_ids_and_clears_on_unlink():
    linked_doc = _document(
        linked_curie="AGR:AGR-Reference-000002",
        linked_title="Linked Title",
        linked_external_ids={"pmid": "99887766", "doi": "10.1234/linked"},
    )
    linked_ref = _session_document_ref(linked_doc)
    assert linked_ref.title == "Uploaded Paper"
    assert linked_ref.reference_curie == "AGR:AGR-Reference-000002"
    assert linked_ref.reference_source is CurationDocumentReferenceSource.CURATOR_LINK
    assert linked_ref.reference_title == "Linked Title"
    assert linked_ref.pmid == "99887766"
    assert linked_ref.doi == "10.1234/linked"

    linked_doc.reference_link = None
    unlinked_ref = _session_document_ref(linked_doc)
    assert unlinked_ref.title == "Uploaded Paper"
    assert unlinked_ref.reference_curie is None
    assert unlinked_ref.reference_source is None
    assert unlinked_ref.reference_title is None
    assert unlinked_ref.pmid is None
    assert unlinked_ref.doi is None


def test_session_document_ref_prefers_source_external_ids_when_present():
    imported_doc = _document(
        imported_curie="AGR:AGR-Reference-000003",
        source_external_ids={"pmid": "11111111", "doi": "10.1234/imported"},
    )
    ref = _document_ref(imported_doc)
    assert ref.reference_curie == "AGR:AGR-Reference-000003"
    assert ref.reference_source is CurationDocumentReferenceSource.IMPORTED
    assert ref.pmid == "11111111"
    assert ref.doi == "10.1234/imported"
