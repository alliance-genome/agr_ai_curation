"""Tests for checksum-backed provider import selection."""

from __future__ import annotations

from dataclasses import replace
from typing import Self

import pytest
from src.lib.document_sources.import_selection import (
    ChecksumImportDecisionStatus,
    provider_metadata_artifacts_for_source,
    select_checksum_import_candidate,
    source_artifact_is_authorized,
)
from src.lib.document_sources.models import (
    DocumentSourceError,
    DocumentSourceHealth,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceConversionResult,
    SourceConversionStatus,
    SourceReference,
)
from agr_ai_curation_alliance.document_sources.abc_literature import (
    ABCLiteratureDocumentSourceProvider,
)
from src.lib.document_sources.models import ProviderBearerKind


class FakeChecksumProvider:
    provider_id = "fake_provider"

    def __init__(self, artifacts: list[SourceArtifact]):
        self.artifacts = artifacts
        self.calls: list[dict[str, str | None]] = []

    async def find_artifacts_by_checksum(
        self,
        checksum: str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[SourceArtifact]:
        self.calls.append(
            {"checksum": checksum, "request_bearer_token": request_bearer_token}
        )
        return self.artifacts

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def resolve_reference(
        self,
        identifier: str,
        *,
        request_bearer_token: str | None = None,
    ) -> SourceReference:
        _ = request_bearer_token
        raise NotImplementedError(identifier)

    async def list_artifacts(
        self,
        reference: SourceReference | str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[SourceArtifact]:
        _ = request_bearer_token
        raise NotImplementedError(reference)

    async def download_artifact(
        self,
        artifact_id: str,
        *,
        request_bearer_token: str | None = None,
    ) -> bytes:
        _ = request_bearer_token
        raise NotImplementedError(artifact_id)

    async def health(self) -> DocumentSourceHealth:
        return DocumentSourceHealth(
            provider=self.provider_id,
            ok=True,
            message="ok",
        )

    def is_main_text_artifact(self, artifact: SourceArtifact) -> bool:
        return _fake_is_main_text_artifact(artifact, provider_id=self.provider_id)

    def is_reference_source_artifact(self, artifact: SourceArtifact) -> bool:
        return (
            artifact.role is SourceArtifactRole.SOURCE_PDF
            and artifact.artifact_format is SourceArtifactFormat.PDF
            and str(artifact.metadata.get("file_class") or "main").strip().casefold()
            == "main"
        )

    def checksum_match_uses_local_pdf(self, source_artifact: SourceArtifact) -> bool:
        return False

    def main_text_artifact_sort_key(self, artifact: SourceArtifact) -> tuple[int, ...]:
        return _fake_main_text_artifact_sort_key(artifact, provider_id=self.provider_id)

    def conversion_exposes_main_text(self, result: SourceConversionResult) -> bool:
        return _fake_conversion_exposes_main_text(result, provider_id=self.provider_id)

    def provider_metadata_artifacts_for_source(
        self,
        source_artifact: SourceArtifact,
        artifacts: list[SourceArtifact] | tuple[SourceArtifact, ...],
    ) -> tuple[SourceArtifact, ...]:
        return tuple(
            artifact
            for artifact in artifacts
            if artifact.role is SourceArtifactRole.PROVIDER_METADATA
            and artifact.reference_curie == source_artifact.reference_curie
        )


class FakeConversionProvider(FakeChecksumProvider):
    def __init__(
        self,
        artifacts: list[SourceArtifact],
        *,
        conversion_result: SourceConversionResult,
        listed_artifacts: list[SourceArtifact] | None = None,
    ):
        super().__init__(artifacts)
        self.conversion_result = conversion_result
        self.listed_artifacts = listed_artifacts or []

    async def request_conversion(
        self,
        reference: SourceReference | SourceArtifact | str,
        *,
        wait: bool = False,
        request_bearer_token: str | None = None,
    ) -> SourceConversionResult:
        self.calls.append(
            {
                "request_conversion": str(
                    reference.reference_curie
                    if isinstance(reference, SourceArtifact)
                    else reference
                ),
                "wait": str(wait),
                "request_bearer_token": request_bearer_token,
            }
        )
        return self.conversion_result

    async def list_artifacts(
        self,
        reference: SourceReference | str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[SourceArtifact]:
        self.calls.append(
            {
                "list_artifacts": str(reference),
                "request_bearer_token": request_bearer_token,
            }
        )
        return self.listed_artifacts


class FakeLocalPdfChecksumProvider(FakeChecksumProvider):
    def checksum_match_uses_local_pdf(self, source_artifact: SourceArtifact) -> bool:
        return source_artifact.artifact_id == "local-only-1"


def _fake_is_main_text_artifact(
    artifact: SourceArtifact,
    *,
    provider_id: str,
) -> bool:
    file_class = str(artifact.metadata.get("file_class") or "").strip().lower()
    display_name = str(artifact.display_name or "").strip().lower()
    combined = f"{file_class} {display_name}"
    if provider_id == "abc_literature":
        return file_class == "converted_merged_main" and "_tei" not in display_name
    return "supplement" not in combined


def _fake_main_text_artifact_sort_key(
    artifact: SourceArtifact,
    *,
    provider_id: str,
) -> tuple[int, ...]:
    file_class = str(artifact.metadata.get("file_class") or "").strip().lower()
    display_name = str(artifact.display_name or "").strip().lower()
    combined = f"{file_class} {display_name}"
    if provider_id == "abc_literature":
        return (0,) if "_nxml" in display_name else (1,)
    if "_nxml" in combined or "nxml" in file_class:
        return (0,)
    if "_merged" in combined or "merged" in file_class:
        return (1,)
    if "tei" in combined:
        return (2,)
    return (10,)


def _fake_conversion_exposes_main_text(
    result: SourceConversionResult,
    *,
    provider_id: str,
) -> bool:
    if provider_id != "abc_literature":
        return result.status in {
            SourceConversionStatus.CONVERTED,
            SourceConversionStatus.RUNNING,
        } and bool(result.converted_classes or result.per_file_progress)
    if "converted_merged_main" in result.converted_classes:
        return True
    for progress in result.per_file_progress:
        converted = progress.get("converted")
        if isinstance(converted, dict) and converted.get("file_class") == "converted_merged_main":
            return True
    return False


def _source(
    artifact_id: str,
    *,
    provider: str = "fake_provider",
    scope: SourceAccessScope = SourceAccessScope.GLOBAL,
    group_ids: tuple[str, ...] = (),
    reference_curie: str = "AGRKB:101",
) -> SourceArtifact:
    return SourceArtifact(
        provider=provider,
        artifact_id=artifact_id,
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie=reference_curie,
        display_name=f"{artifact_id}.pdf",
        md5sum="abc123",
        access_policy=SourceAccessPolicy(scope=scope, group_ids=group_ids),
    )


def _converted(
    artifact_id: str,
    parent_artifact_id: str,
    *,
    provider: str = "fake_provider",
    artifact_format: SourceArtifactFormat = SourceArtifactFormat.MARKDOWN,
    status: SourceArtifactStatus = SourceArtifactStatus.AVAILABLE,
    display_name: str | None = None,
    file_class: str = "converted_merged_main",
) -> SourceArtifact:
    return SourceArtifact(
        provider=provider,
        artifact_id=artifact_id,
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=artifact_format,
        status=status,
        reference_id="101",
        reference_curie="AGRKB:101",
        display_name=display_name or f"{artifact_id}.md",
        parent_artifact_id=parent_artifact_id,
        metadata={"file_class": file_class},
    )


def _provider_metadata(
    artifact_id: str,
    *,
    provider: str = "abc_literature",
    display_name: str = "source-1_image_001",
    file_class: str = "converted_main_figure_metadata",
    status: SourceArtifactStatus = SourceArtifactStatus.AVAILABLE,
) -> SourceArtifact:
    return SourceArtifact(
        provider=provider,
        artifact_id=artifact_id,
        role=SourceArtifactRole.PROVIDER_METADATA,
        artifact_format=SourceArtifactFormat.JSON,
        status=status,
        reference_id="101",
        reference_curie="AGRKB:101",
        display_name=display_name,
        metadata={"file_class": file_class, "file_extension": "json"},
    )


def test_provider_metadata_artifacts_for_source_filters_by_class_and_display_prefix():
    provider = ABCLiteratureDocumentSourceProvider(client=None)  # type: ignore[arg-type]
    source = replace(
        _source("paper", provider="abc_literature"),
        metadata={"file_class": "main", "file_extension": "pdf"},
    )
    main_metadata = _provider_metadata(
        "main-meta",
        display_name="paper_image_001",
        file_class="converted_main_figure_metadata",
    )
    supplement_metadata = _provider_metadata(
        "supp-meta",
        display_name="supplement_image_001",
        file_class="converted_supplement_figure_metadata",
    )

    assert provider_metadata_artifacts_for_source(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        source_artifact=source,
        artifacts=[source, supplement_metadata, main_metadata],
    ) == (main_metadata,)


@pytest.mark.asyncio
async def test_checksum_match_provider_policy_can_require_exact_local_pdf():
    source = _source("local-only-1")
    misleading_main_text = _converted(
        "main-markdown-1",
        source.artifact_id,
    )
    provider = FakeLocalPdfChecksumProvider([source, misleading_main_text])

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=("FB",),
        allow_conversion_request=True,
    )

    assert decision.status is ChecksumImportDecisionStatus.LOCAL_PDF_REQUIRED
    assert decision.is_ready is False
    assert decision.selected is not None
    assert decision.selected.source_artifact is source
    assert decision.selected.converted_artifact is None
    assert decision.selected.provider_metadata_artifacts == ()
    assert decision.message == "Checksum-matched source must use the exact local upload"
    assert decision.metadata == {"text_source": "local_pdf"}
    assert provider.calls == [
        {"checksum": "abc123", "request_bearer_token": None},
    ]


def test_provider_metadata_artifacts_for_source_prefers_exact_png_sidecar_match():
    provider = ABCLiteratureDocumentSourceProvider(client=None)  # type: ignore[arg-type]
    source = replace(
        _source("paper", provider="abc_literature"),
        metadata={"file_class": "main", "file_extension": "pdf"},
    )
    figure_png = SourceArtifact(
        provider="abc_literature",
        artifact_id="fig-png-1",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.UNKNOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="AGRKB:101",
        display_name="paper_image_001",
        metadata={"file_class": "converted_main_figure", "file_extension": "png"},
    )
    matching_metadata = _provider_metadata(
        "matching-meta",
        display_name="paper_image_001",
    )
    prefix_only_metadata = _provider_metadata(
        "prefix-only-meta",
        display_name="paper_image_002",
    )

    assert provider_metadata_artifacts_for_source(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        source_artifact=source,
        artifacts=[source, figure_png, prefix_only_metadata, matching_metadata],
    ) == (matching_metadata,)


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_returns_ready_for_single_authorized_match():
    provider = FakeChecksumProvider([_source("source-1"), _converted("md-1", "source-1")])

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum=" abc123 ",
        authorized_group_ids=(),
    )

    assert provider.calls == [{"checksum": "abc123", "request_bearer_token": None}]
    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.is_ready is True
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "source-1"
    assert decision.selected.converted_artifact.artifact_id == "md-1"


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_carries_provider_metadata_sidecars():
    source = _source("source-1", provider="abc_literature")
    markdown = _converted("md-1", "source-1", provider="abc_literature")
    metadata = _provider_metadata("fig-meta-1")
    provider = FakeChecksumProvider([source, markdown, metadata])
    provider.provider_id = "abc_literature"

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is markdown
    assert decision.selected.provider_metadata_artifacts == (metadata,)


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_does_not_select_metadata_json_as_markdown():
    source = _source("source-1", provider="abc_literature")
    metadata = _provider_metadata("fig-meta-1")
    provider = FakeChecksumProvider([source, metadata])
    provider.provider_id = "abc_literature"

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
        allow_conversion_request=False,
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None
    assert decision.selected.provider_metadata_artifacts == (metadata,)


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_accepts_non_abc_markdown_classes():
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted("md-1", "source-1", file_class="semantic_text"),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "md-1"


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_accepts_same_reference_unparented_markdown():
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            SourceArtifact(
                provider="fake_provider",
                artifact_id="md-reference-1",
                role=SourceArtifactRole.CONVERTED_TEXT,
                artifact_format=SourceArtifactFormat.MARKDOWN,
                status=SourceArtifactStatus.AVAILABLE,
                reference_id="101",
                reference_curie="AGRKB:101",
                display_name="provider.md",
                metadata={"file_class": "semantic_text"},
            ),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "md-reference-1"


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_returns_no_match():
    provider = FakeChecksumProvider([])

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=("FB",),
    )

    assert decision.status is ChecksumImportDecisionStatus.NO_MATCH
    assert decision.selected is None


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_forwards_request_bearer_token():
    provider = FakeChecksumProvider([])

    await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=("FB",),
        request_bearer_token="curator-token",
    )

    assert provider.calls == [
        {"checksum": "abc123", "request_bearer_token": "curator-token"}
    ]


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_requires_source_artifact():
    provider = FakeChecksumProvider([_converted("md-1", "source-1")])

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=("FB",),
    )

    assert decision.status is ChecksumImportDecisionStatus.NO_SOURCE_ARTIFACT


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_blocks_inaccessible_restricted_match():
    provider = FakeChecksumProvider(
        [
            _source("source-1", scope=SourceAccessScope.RESTRICTED, group_ids=("FB",)),
            _converted("md-1", "source-1"),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=("WB",),
    )

    assert decision.status is ChecksumImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_allows_restricted_group_case_insensitive():
    provider = FakeChecksumProvider(
        [
            _source("source-1", scope=SourceAccessScope.RESTRICTED, group_ids=("fb",)),
            _converted("md-1", "source-1"),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=("FB",),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_ambiguous_when_multiple_sources_accessible():
    provider = FakeChecksumProvider(
        [
            _source("source-1", reference_curie="AGRKB:101"),
            _converted("md-1", "source-1"),
            _source("source-2", reference_curie="AGRKB:202"),
            _converted("md-2", "source-2"),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.metadata == {"match_count": 2}


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_prefers_nxml_when_multiple_markdown_children():
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted("md-tei", "source-1", display_name="paper_tei"),
            _converted("md-merged", "source-1", display_name="paper_merged"),
            _converted("md-nxml", "source-1", display_name="paper_nxml"),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "source-1"
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "md-nxml"


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_blocks_ambiguous_equal_nxml_markdown():
    provider = FakeChecksumProvider(
        [
            _source("source-1", provider="abc_literature"),
            _converted(
                "md-nxml-a",
                "source-1",
                provider="abc_literature",
                display_name="paper_a_nxml.md",
            ),
            _converted(
                "md-nxml-b",
                "source-1",
                provider="abc_literature",
                display_name="paper_b_nxml.md",
            ),
        ]
    )
    provider.provider_id = "abc_literature"

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.selected is None
    assert decision.metadata == {"match_count": 2}


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_routes_abc_tei_only_main_to_conversion():
    source = _source("source-1", provider="abc_literature")
    provider = FakeConversionProvider(
        [
            source,
            _converted(
                "md-tei",
                "source-1",
                provider="abc_literature",
                display_name="paper_tei.md",
                file_class="converted_merged_main",
            ),
        ],
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:101",
            job_id="job-abc",
        ),
    )
    provider.provider_id = "abc_literature"

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.CONVERSION_RUNNING
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None
    assert provider.calls == [
        {"checksum": "abc123", "request_bearer_token": None},
        {
            "request_conversion": "AGRKB:101",
            "wait": "False",
            "request_bearer_token": None,
        },
    ]


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_blocks_ambiguous_post_conversion_markdown():
    source = _source("source-1", provider="abc_literature")
    provider = FakeConversionProvider(
        [source],
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.CONVERTED,
            reference_curie="AGRKB:101",
            job_id="job-abc",
            converted_classes=("converted_merged_main",),
        ),
        listed_artifacts=[
            _converted(
                "md-nxml-a",
                "source-1",
                provider="abc_literature",
                display_name="paper_a_nxml.md",
            ),
            _converted(
                "md-nxml-b",
                "source-1",
                provider="abc_literature",
                display_name="paper_b_nxml.md",
            ),
        ],
    )
    provider.provider_id = "abc_literature"

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.selected is None
    assert decision.metadata["conversion_status"] == "converted"
    assert decision.metadata["match_count"] == 2


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_accepts_provider_mapped_readiness():
    source = _source("source-1", provider="abc_literature")
    markdown = _converted("md-1", "source-1", provider="abc_literature")
    provider = FakeConversionProvider(
        [source],
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:101",
            converted_classes=("converted_merged_main",),
        ),
        listed_artifacts=[source, markdown],
    )
    provider.provider_id = "abc_literature"

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is markdown


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_rejects_explicit_unknown_markdown():
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted(
                "md-unknown",
                "source-1",
                status=SourceArtifactStatus.UNKNOWN,
            ),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
        allow_conversion_request=False,
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None
    assert "No converted Markdown artifact" in decision.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sibling_status",
    [SourceArtifactStatus.RUNNING, SourceArtifactStatus.FAILED],
)
async def test_select_checksum_import_candidate_prefers_ready_markdown_with_mixed_statuses(
    sibling_status,
):
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted("md-1", "source-1"),
            _converted("md-2", "source-1", status=sibling_status),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "md-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supplement_status",
    [SourceArtifactStatus.RUNNING, SourceArtifactStatus.FAILED],
)
async def test_select_checksum_import_candidate_ignores_non_main_markdown_status_for_conversion(
    supplement_status,
):
    source = _source("source-1", provider="abc_literature")
    provider = FakeConversionProvider(
        [
            source,
            _converted(
                "md-supplement",
                "source-1",
                provider="abc_literature",
                status=supplement_status,
                file_class="converted_supplement",
            ),
        ],
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:101",
            job_id="job-1",
        ),
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.CONVERSION_RUNNING
    assert provider.calls == [
        {"checksum": "abc123", "request_bearer_token": None},
        {
            "request_conversion": "AGRKB:101",
            "wait": "False",
            "request_bearer_token": None,
        },
    ]


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_keeps_pdf_ready_without_converted_markdown():
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted(
                "xml-1",
                "source-1",
                artifact_format=SourceArtifactFormat.XML,
            ),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "source-1"
    assert decision.selected.converted_artifact is None


@pytest.mark.asyncio
@pytest.mark.parametrize("xml_status", [SourceArtifactStatus.RUNNING, SourceArtifactStatus.FAILED])
async def test_select_checksum_import_candidate_ignores_non_markdown_statuses(xml_status):
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted(
                "xml-1",
                "source-1",
                artifact_format=SourceArtifactFormat.XML,
                status=xml_status,
            ),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_reports_running_conversion():
    metadata = _provider_metadata("fig-meta-1", provider="fake_provider")
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted("md-1", "source-1", status=SourceArtifactStatus.RUNNING),
            metadata,
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.CONVERSION_RUNNING
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None
    assert decision.selected.provider_metadata_artifacts == (metadata,)
    assert decision.conversion_answer is None  # no request was sent


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_reports_failed_conversion():
    provider = FakeChecksumProvider(
        [
            _source("source-1"),
            _converted("md-1", "source-1", status=SourceArtifactStatus.FAILED),
        ]
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.CONVERSION_FAILED
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_requests_conversion_when_supported():
    source = _source("source-1")
    metadata = _provider_metadata("fig-meta-1", provider="fake_provider")
    provider = FakeConversionProvider(
        [source, metadata],
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:101",
            job_id="job-1",
        ),
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
        request_bearer_token="curator-token",
    )

    assert decision.status is ChecksumImportDecisionStatus.CONVERSION_RUNNING
    assert decision.selected is not None
    assert decision.selected.provider_metadata_artifacts == (metadata,)
    assert decision.metadata == {
        "conversion_status": "running",
        "conversion_job_id": "job-1",
    }
    # KANBAN-2191 / ALL-1725: the answer travels with the decision, so the upload
    # records that the request was sent and the wait never sends it again.
    assert decision.conversion_answer is provider.conversion_result
    assert provider.calls == [
        {"checksum": "abc123", "request_bearer_token": "curator-token"},
        {
            "request_conversion": "AGRKB:101",
            "wait": "False",
            "request_bearer_token": "curator-token",
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("conversion_status", "expected_decision_status", "log_level"),
    [
        (SourceConversionStatus.RUNNING, ChecksumImportDecisionStatus.CONVERSION_RUNNING, "INFO"),
        (SourceConversionStatus.FAILED, ChecksumImportDecisionStatus.CONVERSION_FAILED, "WARNING"),
    ],
)
async def test_select_checksum_import_candidate_strips_other_files_conversion_metadata(
    caplog,
    conversion_status: SourceConversionStatus,
    expected_decision_status: ChecksumImportDecisionStatus,
    log_level: str,
):
    """ALL-1343: decision metadata keeps only aggregate status + job ID; per-file details log server-side."""
    source = _source("source-1", provider="abc_literature")
    provider = FakeConversionProvider(
        [source],
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=conversion_status,
            reference_curie="AGRKB:101",
            job_id="job-1",
            converted_classes=("converted_merged_supplement",),
            error_message="WB_secret_supp.docx: internal error",
            per_file_progress=(
                {
                    "source": {"display_name": "WB_secret_main.pdf", "file_class": "main"},
                    "status": "failed",
                    "error": "WB secret parser failure",
                },
            ),
        ),
    )
    provider.provider_id = "abc_literature"

    with caplog.at_level(log_level, logger="src.lib.document_sources.import_selection"):
        decision = await select_checksum_import_candidate(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider=provider,
            checksum="abc123",
            authorized_group_ids=(),
            request_bearer_token="curator-token",
        )

    assert decision.status is expected_decision_status
    assert decision.metadata == {
        "conversion_status": conversion_status.value,
        "conversion_job_id": "job-1",
    }
    detail_logs = [
        record
        for record in caplog.records
        if "WB_secret_main.pdf" in record.getMessage()
    ]
    assert len(detail_logs) == 1
    assert getattr(detail_logs[0], "sentry_skip_event", False) is True


def test_log_provider_conversion_details_logs_class_only_nonfailed_responses(caplog):
    """Class-only readiness diagnostics (no per_file_progress/error_message) still log server-side."""
    from src.lib.document_sources.import_selection import log_provider_conversion_details

    result = SourceConversionResult(
        provider="abc_literature",
        status=SourceConversionStatus.RUNNING,
        reference_curie="AGRKB:101",
        job_id="abc-job-2",
        converted_classes=("converted_merged_main",),
    )

    with caplog.at_level("INFO", logger="src.lib.document_sources.import_selection"):
        log_provider_conversion_details(result, job_id="local-job-2", document_id="doc-2")

    detail_logs = [
        record
        for record in caplog.records
        if "converted_merged_main" in record.getMessage()
    ]
    assert len(detail_logs) == 1
    assert getattr(detail_logs[0], "sentry_skip_event", False) is True


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_reports_no_sources_conversion():
    source = _source("source-1")
    provider = FakeConversionProvider(
        [source],
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.NO_SOURCES,
            reference_curie="AGRKB:101",
            job_id="job-1",
        ),
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
        request_bearer_token="curator-token",
    )

    assert decision.status is ChecksumImportDecisionStatus.NO_CONVERTED_TEXT
    assert decision.message == "Provider has no convertible source for this reference"
    assert decision.metadata == {
        "conversion_status": "no_sources",
        "conversion_job_id": "job-1",
    }


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_can_skip_conversion_request():
    source = _source("source-1")
    provider = FakeConversionProvider(
        [source],
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:101",
            job_id="job-1",
        ),
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
        request_bearer_token=None,
        allow_conversion_request=False,
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact is source
    assert decision.selected.converted_artifact is None
    assert provider.calls == [
        {"checksum": "abc123", "request_bearer_token": None},
    ]


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_uses_reference_level_non_abc_markdown_after_conversion():
    source = _source("source-1")
    nxml_markdown = SourceArtifact(
        provider="fake_provider",
        artifact_id="semantic-md-1",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="AGRKB:101",
        display_name="provider_semantic.md",
        metadata={"file_class": "semantic_text"},
    )
    provider = FakeConversionProvider(
        [source],
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:101",
            job_id="job-1",
            converted_classes=("semantic_text",),
        ),
        listed_artifacts=[source, nxml_markdown],
    )

    decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=(),
    )

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "source-1"
    assert decision.selected.converted_artifact is nxml_markdown


def test_source_artifact_is_authorized_rejects_unknown_access() -> None:
    assert (
        source_artifact_is_authorized(
            _source("source-1", scope=SourceAccessScope.UNKNOWN),
            authorized_group_ids=("FB",),
        )
        is False
    )


@pytest.mark.asyncio
async def test_select_checksum_import_candidate_requires_checksum():
    provider = FakeChecksumProvider([])

    with pytest.raises(DocumentSourceError, match="checksum is required"):
        await select_checksum_import_candidate(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider=provider,
            checksum=" ",
            authorized_group_ids=(),
        )


class _ABCByMd5Client:
    """ABC checksum rows for a reference with no license."""

    def __init__(self, payload: list[dict[str, object]]):
        self.payload = payload

    async def lookup_referencefile_by_md5(
        self,
        md5sum: str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[dict[str, object]]:
        return self.payload

    async def show_reference(
        self, reference: str, *, request_bearer_token: str | None = None
    ) -> dict[str, object]:
        return {
            "curie": reference,
            "reference_id": 101,
            "copyright_license_name": None,
            "copyright_license_open_access": None,
        }


def _abc_by_md5_source(
    *mods: str | None,
    open_access: bool = False,
) -> dict[str, object]:
    return {
        "referencefile_id": 10,
        "reference_id": 101,
        "reference_curie": "AGRKB:101",
        "display_name": "WBPaper00067001",
        "file_class": "main",
        "file_publication_status": "final",
        "file_extension": "pdf",
        "pdf_type": "pdf",
        "md5sum": "abc123",
        "is_annotation": False,
        "open_access": open_access,
        "copyright_license_name": None,
        "referencefile_mods": [
            {"referencefile_mod_id": 7000 + index, "mod_abbreviation": mod}
            for index, mod in enumerate(mods)
        ],
        "converted_referencefiles": [
            {
                "referencefile_id": 11,
                "display_name": "WBPaper00067001_nxml",
                "file_class": "converted_merged_main",
                "file_extension": "md",
            }
        ],
    }


async def _abc_checksum_decision(
    payload: dict[str, object],
    authorized_group_ids: tuple[str, ...],
):
    provider = ABCLiteratureDocumentSourceProvider(
        client=_ABCByMd5Client([payload])  # type: ignore[arg-type]
    )
    return await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        checksum="abc123",
        authorized_group_ids=authorized_group_ids,
        allow_conversion_request=False,
    )


@pytest.mark.asyncio
async def test_abc_checksum_null_and_wb_source_is_importable_by_non_wb_curator():
    decision = await _abc_checksum_decision(_abc_by_md5_source(None, "WB"), ("FB",))

    assert decision.status is ChecksumImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "10"
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "11"


@pytest.mark.asyncio
async def test_abc_checksum_open_access_wb_source_is_importable_by_non_wb_curator():
    decision = await _abc_checksum_decision(
        _abc_by_md5_source("WB", open_access=True), ("FB",)
    )

    assert decision.status is ChecksumImportDecisionStatus.READY


@pytest.mark.asyncio
async def test_abc_checksum_wb_only_source_stays_denied_for_non_wb_curator():
    decision = await _abc_checksum_decision(_abc_by_md5_source("WB"), ("FB",))

    assert decision.status is ChecksumImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None


@pytest.mark.asyncio
async def test_abc_checksum_source_without_mod_entries_stays_denied():
    decision = await _abc_checksum_decision(_abc_by_md5_source(), ("WB",))

    assert decision.status is ChecksumImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None



@pytest.mark.asyncio
async def test_abc_checksum_no_mod_source_is_denied_to_a_caller_without_groups():
    decision = await _abc_checksum_decision(_abc_by_md5_source(None, "WB"), ())

    assert decision.status is ChecksumImportDecisionStatus.ACCESS_DENIED


@pytest.mark.asyncio
async def test_abc_checksum_open_access_source_is_allowed_to_a_caller_without_groups():
    decision = await _abc_checksum_decision(
        _abc_by_md5_source("WB", open_access=True), ()
    )

    assert decision.status is ChecksumImportDecisionStatus.READY


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized_group_ids", [(), ("WB",)], ids=["no_groups", "other_group"])
async def test_select_checksum_import_candidate_keeps_access_denied_distinct_from_no_match(
    authorized_group_ids: tuple[str, ...],
):
    """ALL-1343: authenticated curator on a restricted paper gets ACCESS_DENIED, not NO_MATCH."""
    restricted_provider = FakeChecksumProvider(
        [
            _source("source-1", scope=SourceAccessScope.RESTRICTED, group_ids=("FB",)),
            _converted("md-1", "source-1"),
        ]
    )
    missing_provider = FakeChecksumProvider([])

    denied_decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=restricted_provider,
        checksum="abc123",
        authorized_group_ids=authorized_group_ids,
    )
    no_match_decision = await select_checksum_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=missing_provider,
        checksum="abc123",
        authorized_group_ids=authorized_group_ids,
    )

    assert denied_decision.status is ChecksumImportDecisionStatus.ACCESS_DENIED
    assert denied_decision.selected is None
    assert no_match_decision.status is ChecksumImportDecisionStatus.NO_MATCH
    assert no_match_decision.selected is None


@pytest.mark.parametrize(
    ("authorized_group_ids", "expected"),
    [((), False), (("anything",), True)],
)
def test_any_group_scope_needs_at_least_one_authorized_group(authorized_group_ids, expected):
    artifact = _source("source-1", scope=SourceAccessScope.ANY_GROUP)

    assert (
        source_artifact_is_authorized(artifact, authorized_group_ids=authorized_group_ids)
        is expected
    )


@pytest.mark.asyncio
async def test_failed_status_poll_scrubs_echoed_curator_token_before_logging(caplog):
    from unittest.mock import AsyncMock
    from src.lib.document_sources.import_selection import poll_conversion_status
    from src.lib.document_sources.models import SourceConversionResult, SourceConversionStatus

    token = "synthetic-curator-bearer"
    answer = SourceConversionResult(
        provider="test", status=SourceConversionStatus.FAILED, error_message=f"Refused {token}",
        per_file_progress=({"detail": token},),
    )
    provider = AsyncMock()
    provider.check_conversion_status.return_value = answer
    assert await poll_conversion_status(
        provider, "reference", request_bearer_token=token, job_id="job", document_id="document",
    ) is answer
    assert "[REDACTED]" in caplog.text and token not in caplog.text
