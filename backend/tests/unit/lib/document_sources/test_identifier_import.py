"""Unit tests for document-source identifier imports."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.identifier_import import (
    IdentifierImportService,
    ReferenceImportCandidate,
    ReferenceImportDecision,
    ReferenceImportDecisionStatus,
    normalize_source_identifier,
    parse_source_identifier_batch,
    select_reference_import_candidate,
)
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceHealth,
    NormalizedSourceIdentifier,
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
from src.lib.pdf_jobs.upload_execution_service import (
    ProviderConversionExecutionRequest,
    ProviderMarkdownExecutionRequest,
    UploadExecutionRequest,
)
from src.lib.document_sources.models import ProviderBearerKind
from tests.unit.lib.intake_compensation_contract import IntakeCompensationContract


class _FakePaperLockConnection:
    """In-memory PostgreSQL advisory lock simulator for import compensation tests."""

    held: set[int] = set()

    def execute(self, statement, params):
        sql = str(statement)
        key = params["key"]
        if "pg_try_advisory_lock" in sql:
            taken = key not in self.held
            self.held.add(key)
            return SimpleNamespace(scalar_one=lambda: taken)
        if "pg_advisory_unlock" in sql:
            self.held.discard(key)
            return SimpleNamespace(scalar_one=lambda: True)
        raise AssertionError(f"unexpected lock statement {sql}")

    def commit(self):
        pass

    def close(self):
        pass

    def invalidate(self):
        pass


@pytest.fixture(autouse=True)
def _compensation_lock_and_jobs_fixture(monkeypatch):
    from src.lib.document_sources import identifier_import as import_module

    _FakePaperLockConnection.held = set()
    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakePaperLockConnection()),
        raising=False,
    )
    monkeypatch.setattr(
        import_module.pdf_job_service,
        "get_active_job_for_document",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        import_module.pdf_job_service,
        "mark_failed",
        lambda **_kwargs: None,
    )

    def _open_lock_session(conn=None):
        if conn is not None:
            assert isinstance(conn, _FakePaperLockConnection)
        return None

    monkeypatch.setattr(import_module, "open_paper_lock_session", _open_lock_session)
    monkeypatch.setattr(
        "src.lib.document_files.paper_lock.open_paper_lock_session",
        _open_lock_session,
    )
    yield _FakePaperLockConnection
    assert _FakePaperLockConnection.held == set(), "compensation left paper lock held"


class _ExecuteResult:
    def __init__(self, row=None):
        self._row = row

    def scalars(self):
        return self

    def first(self):
        return self._row


class _FakeSession:
    def __init__(self, sessions):
        self.sessions = sessions
        self.sessions.append(self)
        self.added = []
        self.deleted = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def execute(self, *_args, **_kwargs):
        return _ExecuteResult()

    def add(self, row):
        self.added.append(row)

    def delete(self, row):
        self.deleted.append(row)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class _DispatchRecorder:
    def __init__(self):
        self.upload_calls = []
        self.provider_markdown_calls = []
        self.provider_conversion_calls = []

    async def dispatch_upload_execution(self, *, background_tasks, request):
        self.upload_calls.append({"background_tasks": background_tasks, "request": request})

    async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
        self.provider_markdown_calls.append(
            {"background_tasks": background_tasks, "request": request}
        )

    async def dispatch_provider_conversion_execution(self, *, background_tasks, request):
        self.provider_conversion_calls.append(
            {"background_tasks": background_tasks, "request": request}
        )


class _FakeProvider:
    provider_id = "fake_provider"

    def __init__(self, *, artifacts=None):
        self.artifacts = artifacts
        self.download_error: Exception | None = None
        self.closed = False
        self.resolve_reference_calls = []
        self.download_calls = []
        self.list_artifact_calls = []

    async def aclose(self):
        self.closed = True

    def normalize_identifier(self, identifier: str) -> NormalizedSourceIdentifier:
        original = (identifier or "").strip()
        if not original:
            return NormalizedSourceIdentifier(
                original=identifier,
                normalized=None,
                error="Identifier is empty",
            )
        if original.isdigit():
            return NormalizedSourceIdentifier(original=original, normalized=f"PMID:{original}")
        if original.upper().startswith("PMID:"):
            value = original.split(":", 1)[1].strip()
            if value.isdigit():
                return NormalizedSourceIdentifier(original=original, normalized=f"PMID:{value}")
        return NormalizedSourceIdentifier(
            original=original,
            normalized=None,
            error="Unsupported fake provider identifier",
        )

    async def resolve_reference(
        self,
        identifier: str,
        *,
        request_bearer_token: str | None = None,
    ) -> SourceReference:
        self.resolve_reference_calls.append(
            {"identifier": identifier, "request_bearer_token": request_bearer_token}
        )
        return SourceReference(
            provider=self.provider_id,
            reference_id="ref-123",
            reference_curie="AGRKB:123",
            title="Reference title",
            external_ids={"pmid": "123"},
        )

    async def list_artifacts(self, reference, *, request_bearer_token=None):
        self.list_artifact_calls.append(
            {"reference": reference, "request_bearer_token": request_bearer_token}
        )
        return list(self.artifacts or _ready_artifacts())

    async def find_artifacts_by_checksum(self, checksum: str, *, request_bearer_token=None):
        _ = checksum, request_bearer_token
        return []

    async def download_artifact(self, artifact_id: str, *, request_bearer_token=None) -> bytes:
        self.download_calls.append(
            {"artifact_id": artifact_id, "request_bearer_token": request_bearer_token}
        )
        if getattr(self, "download_error", None):
            raise self.download_error
        return b"%PDF-1.7 fake provider pdf"

    async def health(self) -> DocumentSourceHealth:
        return DocumentSourceHealth(provider=self.provider_id, ok=True, message="ok")

    def is_main_text_artifact(self, artifact: SourceArtifact) -> bool:
        return _fake_is_main_text_artifact(artifact, provider_id=self.provider_id)

    def main_text_artifact_sort_key(self, artifact: SourceArtifact) -> tuple[int, ...]:
        return _fake_main_text_artifact_sort_key(artifact, provider_id=self.provider_id)

    def is_reference_source_artifact(self, artifact: SourceArtifact) -> bool:
        return _fake_is_reference_source_artifact(artifact, provider_id=self.provider_id)

    def reference_source_artifact_sort_key(
        self,
        artifact: SourceArtifact,
        authorized_group_ids: tuple[str, ...] | list[str] | set[str],
    ) -> tuple[int, ...]:
        return _fake_reference_source_artifact_sort_key(
            artifact,
            provider_id=self.provider_id,
            authorized_group_ids=authorized_group_ids,
        )

    def conversion_exposes_main_text(self, result: SourceConversionResult) -> bool:
        return _fake_conversion_exposes_main_text(result, provider_id=self.provider_id)

    def provider_metadata_artifacts_for_source(self, source_artifact, artifacts):
        return tuple(
            artifact
            for artifact in artifacts
            if artifact.role is SourceArtifactRole.PROVIDER_METADATA
            and artifact.reference_curie == source_artifact.reference_curie
        )

    def supplement_file_category(self, artifact: SourceArtifact):
        from src.lib.document_sources.models import SupplementFileCategory

        if artifact.role is SourceArtifactRole.SOURCE_SUPPLEMENT:
            return SupplementFileCategory.CONVERTIBLE
        return None

    def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
        return artifact.role is SourceArtifactRole.CONVERTED_TEXT and bool(artifact.parent_artifact_id)

    def supplement_text_artifact_sort_key(self, artifact: SourceArtifact) -> tuple[int, ...]:
        del artifact
        return (0,)

    def converted_text_has_single_title(self, original: SourceArtifact) -> bool:
        del original
        return False

    def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
        del original
        return False


class _FakeConversionProvider(_FakeProvider):
    def __init__(
        self,
        *,
        artifacts=None,
        conversion_result: SourceConversionResult,
        post_conversion_artifacts=None,
    ):
        super().__init__(artifacts=artifacts)
        self.conversion_result = conversion_result
        self.post_conversion_artifacts = post_conversion_artifacts
        self.request_conversion_calls = []

    async def request_conversion(
        self,
        reference,
        *,
        wait=False,
        request_bearer_token=None,
    ):
        self.request_conversion_calls.append(
            {
                "reference": reference,
                "wait": wait,
                "request_bearer_token": request_bearer_token,
            }
        )
        if self.post_conversion_artifacts is not None:
            self.artifacts = self.post_conversion_artifacts
        return self.conversion_result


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


def _fake_is_reference_source_artifact(
    artifact: SourceArtifact,
    *,
    provider_id: str,
) -> bool:
    if provider_id != "abc_literature":
        return True
    return artifact.metadata.get("file_class") == "main"


def _fake_reference_source_artifact_sort_key(
    artifact: SourceArtifact,
    *,
    provider_id: str,
    authorized_group_ids: tuple[str, ...] | list[str] | set[str],
) -> tuple[int, ...]:
    if provider_id != "abc_literature":
        return (0,)
    tier = (
        0
        if artifact.metadata.get("file_publication_status") == "final"
        and artifact.metadata.get("pdf_type") == "pdf"
        else 1
    )
    authorized = {str(group_id).strip().casefold() for group_id in authorized_group_ids}
    artifact_mods = {mod.strip().casefold() for mod in artifact.access_policy.group_ids}
    if (
        artifact.access_policy.scope is SourceAccessScope.RESTRICTED
        and authorized.intersection(artifact_mods)
    ):
        return (tier, 0)
    if artifact.access_policy.scope is SourceAccessScope.GLOBAL:
        return (tier, 1)
    return (tier, 10)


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


def _ready_artifacts():
    source = SourceArtifact(
        provider="fake_provider",
        artifact_id="pdf-1",
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="ref-123",
        reference_curie="AGRKB:123",
        display_name="provider-paper.pdf",
        md5sum="source-md5",
        access_policy=SourceAccessPolicy(
            scope=SourceAccessScope.RESTRICTED,
            group_ids=("FB",),
        ),
    )
    converted = SourceArtifact(
        provider="fake_provider",
        artifact_id="md-1",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="ref-123",
        reference_curie="AGRKB:123",
        display_name="provider-paper.md",
        parent_artifact_id="pdf-1",
        metadata={"file_class": "converted_merged_main", "file_extension": "md"},
    )
    return (source, converted)


def _source_artifact(
    *,
    artifact_id="pdf-1",
    provider="fake_provider",
    access_scope=SourceAccessScope.RESTRICTED,
    group_ids=("FB",),
    display_name="provider-paper.pdf",
    md5sum="source-md5",
    metadata=None,
):
    return SourceArtifact(
        provider=provider,
        artifact_id=artifact_id,
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="ref-123",
        reference_curie="AGRKB:123",
        display_name=display_name,
        md5sum=md5sum,
        access_policy=SourceAccessPolicy(scope=access_scope, group_ids=group_ids),
        # A canonical main PDF unless a test says otherwise.
        metadata=metadata
        or {"file_class": "main", "file_publication_status": "final", "pdf_type": "pdf"},
    )


def _converted_artifact(
    *,
    artifact_id,
    provider="fake_provider",
    parent_artifact_id: str | None = "pdf-1",
    display_name="provider-paper.md",
    file_class="converted_merged_main",
    status=SourceArtifactStatus.AVAILABLE,
):
    return SourceArtifact(
        provider=provider,
        artifact_id=artifact_id,
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=status,
        reference_id="ref-123",
        reference_curie="AGRKB:123",
        display_name=display_name,
        parent_artifact_id=parent_artifact_id,
        metadata={"file_class": file_class, "file_extension": "md"},
    )


def _provider_metadata_artifact(*, artifact_id="figure-meta-1"):
    return SourceArtifact(
        provider="fake_provider",
        artifact_id=artifact_id,
        role=SourceArtifactRole.PROVIDER_METADATA,
        artifact_format=SourceArtifactFormat.JSON,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="ref-123",
        reference_curie="AGRKB:123",
        display_name="provider-paper_image_001",
        metadata={
            "file_class": "converted_main_figure_metadata",
            "file_extension": "json",
        },
    )


def test_normalize_source_identifier_delegates_to_provider():
    seen: list[str] = []

    class _CustomProvider:
        def normalize_identifier(self, identifier: str) -> NormalizedSourceIdentifier:
            seen.append(identifier)
            if identifier.isdigit():
                return NormalizedSourceIdentifier(original=identifier, normalized=f"CUSTOM:{identifier}")
            return NormalizedSourceIdentifier(
                original=identifier,
                normalized=None,
                error="Unsupported custom identifier",
            )

    provider = _CustomProvider()

    accepted = normalize_source_identifier("  123  ", provider=provider)
    rejected = normalize_source_identifier("doi:10.123/example", provider=provider)

    assert accepted == NormalizedSourceIdentifier(original="123", normalized="CUSTOM:123")
    assert rejected.normalized is None
    assert rejected.error == "Unsupported custom identifier"
    assert seen == ["123", "doi:10.123/example"]


def test_normalize_source_identifier_rejects_empty_input_with_conforming_provider():
    provider = _FakeProvider()
    provider.normalize_identifier = Mock(side_effect=AssertionError("should not be called"))

    for raw in ("", "   "):
        result = normalize_source_identifier(raw, provider=provider)
        assert result == NormalizedSourceIdentifier(
            original=raw,
            normalized=None,
            error="Identifier is empty",
        )


def test_normalize_source_identifier_requires_provider_normalizer():
    class _MissingNormalizerProvider:
        provider_id = "misconfigured"

    class _NonCallableNormalizerProvider:
        provider_id = "misconfigured"
        normalize_identifier = None

    with pytest.raises(TypeError):
        normalize_source_identifier("123")  # type: ignore[call-arg]

    for raw in ("123", ""):
        with pytest.raises(AttributeError):
            normalize_source_identifier(raw, provider=_MissingNormalizerProvider())  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="callable normalize_identifier"):
            normalize_source_identifier(raw, provider=_NonCallableNormalizerProvider())  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["import", "resolve"])
@pytest.mark.parametrize("misconfiguration", ["missing", "non_callable"])
async def test_identifier_import_and_resolve_fail_when_provider_lacks_normalizer(
    monkeypatch, step, misconfiguration,
):
    from src.lib.document_sources import identifier_import as module

    class _MissingNormalizerProvider:
        provider_id = "misconfigured"

        def __init__(self):
            self.closed = False
            self.resolve_reference = AsyncMock(
                side_effect=AssertionError("must not fall back to PMID or call resolve_reference")
            )

        async def aclose(self):
            self.closed = True

    class _NonCallableNormalizerProvider(_MissingNormalizerProvider):
        normalize_identifier = None

    provider = (
        _MissingNormalizerProvider()
        if misconfiguration == "missing"
        else _NonCallableNormalizerProvider()
    )
    capture = Mock()
    monkeypatch.setattr(module, "report_runtime_exception", capture)
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,  # type: ignore[arg-type,return-value]
    )
    context = DocumentSourceRequestContext(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider_groups=(),
        authorized_group_ids=(),
        curator_token="curator-token",
    )

    expected_exc = AttributeError if misconfiguration == "missing" else TypeError
    with pytest.raises(expected_exc) as exc_info:
        if step == "import":
            await service.import_identifiers(
                background_tasks=BackgroundTasks(),
                identifiers="123,456,789",
                user={"sub": "user-1"},
                document_source_context=context,
            )
        else:
            await service.resolve_identifiers(
                identifiers="123,456,789",
                user={"sub": "user-1"},
                document_source_context=context,
            )

    if misconfiguration == "missing":
        assert exc_info.value.name == "normalize_identifier"
    else:
        assert "callable normalize_identifier" in str(exc_info.value)
    assert provider.closed is True
    provider.resolve_reference.assert_not_called()
    capture.assert_not_called()


def test_parse_source_identifier_batch_enforces_limit():
    with pytest.raises(ValueError, match="At most 2 identifiers"):
        parse_source_identifier_batch("1,2,3", batch_limit=2)


@pytest.mark.asyncio
async def test_select_reference_import_candidate_selects_authorized_pdf_and_markdown():
    provider = _FakeProvider()

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
        request_bearer_token="curator-token",
    )

    assert decision.status == ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "pdf-1"
    assert decision.selected.converted_artifact.artifact_id == "md-1"
    assert provider.resolve_reference_calls == [
        {"identifier": "PMID:123", "request_bearer_token": "curator-token"}
    ]
    assert provider.list_artifact_calls[0]["request_bearer_token"] == "curator-token"


@pytest.mark.asyncio
async def test_select_reference_import_candidate_rejects_inaccessible_pdf():
    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=_FakeProvider(),
        identifier="PMID:123",
        authorized_group_ids=("WB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None


@pytest.mark.parametrize(
    ("pmid", "mod_pdf_id", "shared_pdf_id", "converted_id", "pmc_stem"),
    (
        ("41902664", "5013742", "5015962", "5020781", "PMC13232752.1"),
        ("41902692", "5013740", "5018839", "5020796", "PMC13232516.1"),
    ),
)
@pytest.mark.asyncio
async def test_select_reference_import_candidate_prefers_abc_mod_pdf_over_shared_pmc(
    pmid: str,
    mod_pdf_id: str,
    shared_pdf_id: str,
    converted_id: str,
    pmc_stem: str,
):
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(
                artifact_id=mod_pdf_id,
                provider="abc_literature",
                group_ids=("FB",),
                display_name=pmid,
                md5sum="fb-pdf-md5",
                metadata={
                    "file_class": "main",
                    "file_publication_status": "final",
                    "pdf_type": "pdf",
                },
            ),
            _source_artifact(
                artifact_id=shared_pdf_id,
                provider="abc_literature",
                access_scope=SourceAccessScope.GLOBAL,
                group_ids=(),
                display_name=pmc_stem,
                md5sum="pmc-pdf-md5",
                metadata={
                    "file_class": "main",
                    "file_publication_status": "final",
                    "pdf_type": "pdf",
                },
            ),
            _converted_artifact(
                artifact_id=converted_id,
                provider="abc_literature",
                parent_artifact_id=None,
                display_name=f"{pmc_stem}_nxml",
                file_class="converted_merged_main",
            ),
        )
    )
    provider.provider_id = "abc_literature"

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier=f"PMID:{pmid}",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.READY
    selected = decision.selected
    assert selected is not None
    assert selected.source_artifact.artifact_id == mod_pdf_id
    converted = selected.converted_artifact
    assert converted is not None
    assert converted.artifact_id == converted_id


@pytest.mark.asyncio
async def test_select_reference_import_candidate_keeps_true_abc_mod_tie_ambiguous():
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(
                artifact_id="fb-pdf",
                provider="abc_literature",
                group_ids=("FB",),
                display_name="flybase-paper",
                md5sum="fb-pdf-md5",
                metadata={
                    "file_class": "main",
                    "file_publication_status": "final",
                    "pdf_type": "pdf",
                },
            ),
            _source_artifact(
                artifact_id="wb-pdf",
                provider="abc_literature",
                group_ids=("WB",),
                display_name="wormbase-paper",
                md5sum="wb-pdf-md5",
                metadata={
                    "file_class": "main",
                    "file_publication_status": "final",
                    "pdf_type": "pdf",
                },
            ),
            _source_artifact(
                artifact_id="pmc-pdf",
                provider="abc_literature",
                access_scope=SourceAccessScope.GLOBAL,
                group_ids=(),
                display_name="PMC-paper",
                md5sum="pmc-pdf-md5",
                metadata={
                    "file_class": "main",
                    "file_publication_status": "final",
                    "pdf_type": "pdf",
                },
            ),
        )
    )
    provider.provider_id = "abc_literature"

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB", "WB"),
    )

    assert decision.status == ReferenceImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.selected is None
    assert decision.metadata == {"match_count": 2}


@pytest.mark.asyncio
async def test_select_reference_import_candidate_without_provider_preference_stays_ambiguous():
    class _ProviderWithoutSourcePreference:
        provider_id = "provider_without_preference"

        def is_reference_source_artifact(self, artifact):
            return True

        async def resolve_reference(self, identifier, *, request_bearer_token=None):
            _ = identifier, request_bearer_token
            return SourceReference(
                provider=self.provider_id,
                reference_id="ref-123",
                reference_curie="AGRKB:123",
            )

        async def list_artifacts(self, reference, *, request_bearer_token=None):
            _ = reference, request_bearer_token
            return [
                _source_artifact(artifact_id="pdf-1", provider=self.provider_id),
                _source_artifact(artifact_id="pdf-2", provider=self.provider_id),
            ]

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=_ProviderWithoutSourcePreference(),  # type: ignore[arg-type]
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.selected is None
    assert decision.metadata == {"match_count": 2}


@pytest.mark.asyncio
async def test_select_reference_import_candidate_keeps_pdf_ready_without_matching_markdown():
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(artifact_id="md-other", parent_artifact_id="pdf-2"),
        )
    )

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "pdf-1"
    assert decision.selected.converted_artifact is None


@pytest.mark.asyncio
async def test_select_reference_import_candidate_requests_conversion_when_supported():
    provider = _FakeConversionProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(artifact_id="md-other", parent_artifact_id="pdf-2"),
        ),
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:123",
            job_id="job-abc",
        ),
    )

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
        request_bearer_token="curator-token",
    )

    assert decision.status == ReferenceImportDecisionStatus.CONVERSION_RUNNING
    assert decision.metadata == {
        "conversion_status": "running",
        "conversion_job_id": "job-abc",
    }
    assert provider.request_conversion_calls == [
        {
            "reference": decision.reference,
            "wait": False,
            "request_bearer_token": "curator-token",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("conversion_status", "expected_decision_status", "log_level"),
    [
        (SourceConversionStatus.RUNNING, ReferenceImportDecisionStatus.CONVERSION_RUNNING, "INFO"),
        (SourceConversionStatus.FAILED, ReferenceImportDecisionStatus.CONVERSION_FAILED, "WARNING"),
    ],
)
async def test_select_reference_import_candidate_strips_other_files_conversion_metadata(
    caplog,
    conversion_status: SourceConversionStatus,
    expected_decision_status: str,
    log_level: str,
):
    """ALL-1343: decision metadata keeps only aggregate status + job ID; per-file details log server-side."""
    provider = _FakeConversionProvider(
        artifacts=(_source_artifact(artifact_id="pdf-1", provider="abc_literature"),),
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=conversion_status,
            reference_curie="AGRKB:123",
            job_id="job-abc",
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
        decision = await select_reference_import_candidate(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider=provider,
            identifier="PMID:123",
            authorized_group_ids=("FB",),
            request_bearer_token="curator-token",
        )

    assert decision.status == expected_decision_status
    assert decision.metadata == {
        "conversion_status": conversion_status.value,
        "conversion_job_id": "job-abc",
    }
    detail_logs = [
        record
        for record in caplog.records
        if "WB_secret_main.pdf" in record.getMessage()
    ]
    assert len(detail_logs) == 1
    assert getattr(detail_logs[0], "sentry_skip_event", False) is True


@pytest.mark.asyncio
async def test_select_reference_import_candidate_uses_reference_nxml_after_conversion():
    source = _source_artifact(artifact_id="pdf-1")
    nxml_markdown = _converted_artifact(
        artifact_id="md-nxml",
        parent_artifact_id=None,
        display_name="provider_nxml.md",
        file_class="converted_merged_main",
    )
    provider = _FakeConversionProvider(
        artifacts=(source,),
        post_conversion_artifacts=(source, nxml_markdown),
        conversion_result=SourceConversionResult(
            provider="fake_provider",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:123",
            job_id="job-abc",
            converted_classes=("converted_merged_main",),
        ),
    )

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "md-nxml"


@pytest.mark.asyncio
async def test_select_reference_import_candidate_accepts_provider_mapped_readiness():
    source = _source_artifact(artifact_id="pdf-1", provider="abc_literature")
    markdown = _converted_artifact(
        artifact_id="md-1",
        provider="abc_literature",
        parent_artifact_id=None,
    )
    provider = _FakeConversionProvider(
        artifacts=(source,),
        post_conversion_artifacts=(source, markdown),
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.RUNNING,
            converted_classes=("converted_merged_main",),
        ),
    )
    provider.provider_id = "abc_literature"

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is markdown


@pytest.mark.asyncio
async def test_select_reference_import_candidate_rejects_explicit_unknown_markdown():
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(
                artifact_id="md-unknown",
                status=SourceArtifactStatus.UNKNOWN,
            ),
        )
    )

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None
    assert "No converted main Markdown artifact" in decision.message


@pytest.mark.asyncio
async def test_select_reference_import_candidate_prefers_canonical_nxml_markdown():
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(
                artifact_id="md-tei",
                display_name="provider_tei.md",
                file_class="converted_merged_main",
            ),
            _converted_artifact(
                artifact_id="md-merged",
                display_name="provider_merged.md",
                file_class="converted_merged_main",
            ),
            _converted_artifact(
                artifact_id="md-nxml",
                display_name="provider_nxml.md",
                file_class="converted_merged_main",
            ),
        )
    )

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact.artifact_id == "md-nxml"


@pytest.mark.asyncio
async def test_select_reference_import_candidate_routes_abc_tei_only_main_to_conversion():
    source = _source_artifact(artifact_id="pdf-1", provider="abc_literature")
    provider = _FakeConversionProvider(
        artifacts=(
            source,
            _converted_artifact(
                artifact_id="md-tei",
                provider="abc_literature",
                display_name="provider_tei.md",
                file_class="converted_merged_main",
            ),
        ),
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:123",
            job_id="job-abc",
        ),
    )
    provider.provider_id = "abc_literature"

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.CONVERSION_RUNNING
    assert decision.selected is not None
    assert decision.selected.converted_artifact is None
    assert provider.request_conversion_calls == [
        {
            "reference": decision.reference,
            "wait": False,
            "request_bearer_token": None,
        }
    ]


@pytest.mark.asyncio
async def test_select_reference_import_candidate_blocks_ambiguous_post_conversion_markdown():
    source = _source_artifact(artifact_id="pdf-1", provider="abc_literature")
    provider = _FakeConversionProvider(
        artifacts=(source,),
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.CONVERTED,
            reference_curie="AGRKB:123",
            job_id="job-abc",
            converted_classes=("converted_merged_main",),
        ),
        post_conversion_artifacts=(
            source,
            _converted_artifact(
                artifact_id="md-nxml-a",
                provider="abc_literature",
                display_name="provider_nxml.md",
                file_class="converted_merged_main",
            ),
            _converted_artifact(
                artifact_id="md-nxml-b",
                provider="abc_literature",
                display_name="provider_nxml.md",
                file_class="converted_merged_main",
            ),
        ),
    )
    provider.provider_id = "abc_literature"

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.selected is None
    assert decision.metadata["conversion_status"] == "converted"
    assert decision.metadata["match_count"] == 2
    assert provider.request_conversion_calls == [
        {
            "reference": decision.reference,
            "wait": False,
            "request_bearer_token": None,
        }
    ]


@pytest.mark.asyncio
async def test_select_reference_import_candidate_blocks_ambiguous_main_markdown():
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(
                artifact_id="md-nxml-a",
                display_name="provider_a_nxml.md",
                file_class="converted_merged_main",
            ),
            _converted_artifact(
                artifact_id="md-nxml-b",
                display_name="provider_b_nxml.md",
                file_class="converted_merged_main",
            ),
        )
    )

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:123",
        authorized_group_ids=("FB",),
    )

    assert decision.status == ReferenceImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.selected is None
    assert decision.metadata == {"match_count": 2}


@pytest.mark.asyncio
async def test_identifier_import_service_returns_partial_success_and_dispatches_pdf_backed_import(tmp_path):
    sessions = []
    created_documents = []
    metadata = _provider_metadata_artifact()
    provider = _FakeProvider(artifacts=(*_ready_artifacts(), metadata))
    dispatch_recorder = _DispatchRecorder()
    jobs = []

    async def _create_document(user_sub, document):
        created_documents.append((user_sub, document))
        return {"success": True, "document_id": document.id}

    def _create_job(**kwargs):
        jobs.append(kwargs)
        return SimpleNamespace(job_id=f"job-{len(jobs)}")

    service = IdentifierImportService(
        upload_execution_service=dispatch_recorder,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=_create_document,
        create_job_fn=_create_job,
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=lambda *_args, **_kwargs: None,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123, doi:10.123/example",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token=" curator-token ",
        ),
    )

    assert result.requested_count == 2
    assert result.imported_count == 1
    assert result.error_count == 1
    assert result.results[0].status == "imported"
    assert result.results[0].normalized_identifier == "PMID:123"
    assert result.results[1].status == "error"
    assert result.results[1].error_code == "invalid_identifier"
    assert created_documents[0][0] == "user-1"
    assert created_documents[0][1].source_provenance["viewer_mode"] == "local_pdf"

    added_records = [row for session in sessions for row in session.added]
    assert added_records
    assert added_records[0].main_file.display_mode == "local_pdf"
    # Writer pin (P9a): a pending local PDF with a placeholder page count. The
    # viewer's per-file routes serve it only once the file is ready.
    assert (added_records[0].main_file.status, added_records[0].main_file.page_count) == ("pending", 1)
    assert added_records[0].document_kind == "library" and added_records[0].next_chunk_index == 0
    assert added_records[0].main_file.file_path.endswith("/provider-paper.pdf")
    assert added_records[0].main_file.source_import_status == "pending"
    assert (tmp_path / added_records[0].main_file.file_path).exists()

    assert len(dispatch_recorder.provider_markdown_calls) == 1
    provider_request = dispatch_recorder.provider_markdown_calls[0]["request"]
    assert isinstance(provider_request, ProviderMarkdownExecutionRequest)
    assert provider_request.converted_artifact_id == "md-1"
    assert provider_request.curator_token == "curator-token"
    assert provider_request.figure_metadata_artifact_ids == (metadata.artifact_id,)
    assert provider_request.source_provenance["viewer_mode"] == "local_pdf"
    assert provider_request.file_path == tmp_path / added_records[0].main_file.file_path
    assert provider.download_calls == [
        {"artifact_id": "pdf-1", "request_bearer_token": "curator-token"}
    ]
    assert provider.resolve_reference_calls[0]["request_bearer_token"] == "curator-token"
    assert provider.list_artifact_calls[0]["request_bearer_token"] == "curator-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("operational", [False, True])
@pytest.mark.parametrize("reporter_broken", [False, True])
async def test_identifier_import_reports_source_pdf_download_access_denied(tmp_path, monkeypatch, caplog, operational, reporter_broken):
    from src.lib.document_sources import identifier_import as module
    from src.lib.document_sources.models import DocumentSourceError
    captures = []
    def capture(exc, **kwargs):
        captures.append((exc, kwargs))
        if reporter_broken:
            raise RuntimeError("reporter unavailable")
        return True
    monkeypatch.setattr(module, "report_runtime_exception", capture)
    sessions = []
    provider = _FakeProvider()
    provider.download_error = (DocumentSourceError if operational else DocumentSourceAccessDenied)(
        "private-download-error"
    )
    dispatch_recorder = _DispatchRecorder()

    service = IdentifierImportService(
        upload_execution_service=dispatch_recorder,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=lambda *_args, **_kwargs: None,
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="unused"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=lambda *_args, **_kwargs: None,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="PMID:123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.error_count == 1
    assert result.results[0].status == "error"
    assert result.results[0].error_code == ("document_source_unavailable" if operational else "document_source_access_denied")
    assert len(captures) == int(operational)
    source_warnings = [record for record in caplog.records if record.name == module.logger.name]
    assert source_warnings
    assert all(getattr(record, "sentry_skip_event", False) for record in source_warnings)
    assert "private-download-error" not in caplog.text
    assert "PMID:123" not in caplog.text
    assert dispatch_recorder.provider_markdown_calls == []
    assert dispatch_recorder.provider_conversion_calls == []
    assert dispatch_recorder.upload_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["import", "resolve"])
@pytest.mark.parametrize("phase", ["normalization", "lookup"])
@pytest.mark.parametrize(
    ("reporter_broken", "strict_redaction"),
    [(False, False), (False, True), (True, False)],
    ids=["capture", "strict_capture", "capture_fails"],
)
async def test_source_failure_preserves_item_and_redacts_telemetry(
    monkeypatch, caplog, step, phase, reporter_broken, strict_redaction,
):
    import logging

    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.transport import Transport
    from src.lib.document_sources import identifier_import as module
    from src.lib.document_sources.models import DocumentSourceError
    from src.lib.observability.sentry import before_send

    identifier = "PMID:987654321"
    outer_detail = "fake-private-provider-message"
    cause_detail = "fake-private-provider-url"
    reporter_detail = "fake-private-capture-error"

    def fail(*args, **kwargs):
        try:
            raise OSError(cause_detail)
        except OSError as cause:
            raise DocumentSourceError(outer_detail) from cause

    provider = _FakeProvider()
    provider.resolve_reference = AsyncMock(side_effect=fail)
    service = IdentifierImportService(
        provider_factory=fail if phase == "normalization" else lambda: provider,
        upload_execution_service=_DispatchRecorder(),
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
    )
    kwargs = dict(
        identifiers=identifier, user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR, provider_groups=(),
            authorized_group_ids=(), curator_token="curator-token",
        ),
    )
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            for item in envelope.items:
                if item.headers["type"] == "event":
                    events.append(item.get_event())

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true" if strict_redaction else "false")
    report = Mock(wraps=module.report_runtime_exception)
    if reporter_broken:
        report.side_effect = RuntimeError(reporter_detail)
    monkeypatch.setattr(module, "report_runtime_exception", report)

    with sentry_sdk.Client(
        dsn="https://public@example.invalid/1", transport=MemoryTransport, before_send=before_send,
        default_integrations=False, integrations=[LoggingIntegration(event_level=logging.WARNING)],
        include_local_variables=False,
    ) as client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        scope.add_event_processor(lambda event, hint: {**event, "request": {"url": f"/source/{identifier}"}})
        if step == "import":
            result = await service.import_identifiers(background_tasks=BackgroundTasks(), **kwargs)
        else:
            result = await service.resolve_identifiers(**kwargs)

    assert result.requested_count == result.error_count == 1
    item, = result.results
    assert item.identifier == identifier
    assert item.normalized_identifier == (None if phase == "normalization" else identifier)
    assert (item.status, item.error_code, item.message) == (
        "error", "document_source_unavailable", "Document-source lookup is unavailable.",
    )
    operation = "source_normalization_failed" if phase == "normalization" else f"source_{step}_failed"
    report.assert_called_once()
    error, = report.call_args.args
    assert type(error) is RuntimeError
    assert str(error) == "Document-source identifier lookup failed"
    assert error.__traceback__ is not None
    assert error.__cause__ is error.__context__ is None
    assert report.call_args.kwargs["include_request"] is False
    warnings = [r for r in caplog.records if r.name == module.__name__]
    assert warnings and all(getattr(r, "sentry_skip_event", False) for r in warnings)
    for private in (identifier, outer_detail, cause_detail, reporter_detail):
        assert private not in caplog.text
        assert private not in repr(events)
    if reporter_broken:
        assert events == []
    else:
        event, = events
        assert "request" not in event
        assert event["contexts"]["runtime_exception"] == {
            "component": "identifier_import", "operation": operation, "type": "DocumentSourceError",
        }
        exception, = event["exception"]["values"]
        assert exception["type"] == "RuntimeError"
        assert exception["value"] == ("[Filtered]" if strict_redaction else str(error))


def test_source_failure_skips_previously_reported_cause(monkeypatch):
    from src.lib.document_sources import identifier_import as module
    from src.lib.document_sources.models import DocumentSourceError

    cause = OSError("already captured")
    monkeypatch.setattr(cause, "_ai_curation_sentry_captured", True, raising=False)
    error = DocumentSourceError("provider unavailable")
    error.__cause__ = cause
    report = Mock()
    monkeypatch.setattr(module, "report_runtime_exception", report)

    module._report_source_failure(error, "source_resolve_failed")
    report.assert_not_called()


def test_source_failure_propagates_cancellation(monkeypatch):
    import asyncio

    from src.lib.document_sources import identifier_import as module
    from src.lib.document_sources.models import DocumentSourceError

    monkeypatch.setattr(module, "report_runtime_exception", Mock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        module._report_source_failure(DocumentSourceError("provider unavailable"), "source_import_failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("import_mode", [False, True])
async def test_reference_not_found_is_per_item_without_runtime_error(tmp_path, monkeypatch, import_mode):
    from src.lib.document_sources.models import DocumentSourceReferenceNotFound

    class MissingProvider(_FakeProvider):
        async def list_artifacts(self, reference, **kwargs):
            return []

        async def resolve_reference(self, identifier, **kwargs):
            if identifier == "PMID:123":
                raise DocumentSourceReferenceNotFound("Check the publication identifier or upload the PDF.")
            return await super().resolve_reference(identifier, **kwargs)

    provider = MissingProvider(artifacts=())
    reports = []
    monkeypatch.setattr("src.lib.document_sources.identifier_import._report_source_failure", lambda *args: reports.append(args))
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        provider_factory=lambda: provider,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        import_batch_limit_provider=lambda: 10,
    )
    kwargs = dict(
        identifiers="123,456", user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",), authorized_group_ids=("FB",), curator_token="curator-token",
        ),
    )
    if import_mode:
        result = await service.import_identifiers(background_tasks=BackgroundTasks(), **kwargs)
    else:
        result = await service.resolve_identifiers(**kwargs)
    assert len(result.results) == 2
    assert result.results[0].error_code == "document_source_reference_not_found"
    assert "Check the publication" in result.results[0].message
    assert result.results[1].error_code == "document_source_no_source_artifact"
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize("import_mode", [False, True], ids=["resolve", "import"])
@pytest.mark.parametrize("authorized_group_ids", [(), ("WB",)], ids=["no_groups", "other_group"])
async def test_identifier_resolve_and_import_keep_access_denied_distinct_from_not_found(
    tmp_path,
    import_mode: bool,
    authorized_group_ids: tuple[str, ...],
):
    """ALL-1343: authenticated curator without an authorized group on a restricted
    paper gets ACCESS_DENIED, distinct from NO_SOURCE_ARTIFACT and REFERENCE_NOT_FOUND."""
    from src.lib.document_sources.models import DocumentSourceReferenceNotFound

    class _MixedProvider(_FakeProvider):
        async def resolve_reference(self, identifier, **kwargs):
            if identifier == "PMID:404":
                raise DocumentSourceReferenceNotFound("Reference not found.")
            return SourceReference(
                provider=self.provider_id,
                reference_id=identifier,
                reference_curie=f"AGRKB:{identifier.split(':', 1)[1]}",
                title=f"Title for {identifier}",
            )

        async def list_artifacts(self, reference, **kwargs):
            if reference.reference_curie == "AGRKB:403":
                return [
                    _source_artifact(
                        artifact_id="pdf-fb-only",
                        access_scope=SourceAccessScope.RESTRICTED,
                        group_ids=("FB",),
                    ),
                ]
            return []

    provider = _MixedProvider(artifacts=())
    dispatch = _DispatchRecorder()
    service = IdentifierImportService(
        upload_execution_service=dispatch,
        provider_factory=lambda: provider,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        import_batch_limit_provider=lambda: 10,
    )
    kwargs = dict(
        identifiers="403,204,404",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=(),
            authorized_group_ids=authorized_group_ids,
            curator_token="curator-token",
        ),
    )

    if import_mode:
        result = await service.import_identifiers(background_tasks=BackgroundTasks(), **kwargs)
    else:
        result = await service.resolve_identifiers(**kwargs)

    assert [item.error_code for item in result.results] == [
        "document_source_access_denied",
        "document_source_no_source_artifact",
        "document_source_reference_not_found",
    ]
    assert provider.download_calls == []
    assert dispatch.upload_calls == []
    assert dispatch.provider_markdown_calls == []
    assert dispatch.provider_conversion_calls == []


@pytest.mark.asyncio
async def test_identifier_import_service_resolve_does_not_download_or_dispatch(tmp_path):
    sessions = []
    provider = _FakeConversionProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(artifact_id="md-other", parent_artifact_id="pdf-2"),
        ),
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:123",
            job_id="job-abc",
        ),
    )
    provider.provider_id = "abc_literature"
    dispatch_recorder = _DispatchRecorder()

    service = IdentifierImportService(
        upload_execution_service=dispatch_recorder,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.resolve_identifiers(
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.requested_count == 1
    assert result.imported_count == 0
    assert result.error_count == 0
    assert result.results[0].status == "resolved"
    assert result.results[0].filename == "provider-paper.pdf"
    assert result.results[0].source_provenance["viewer_mode"] == "local_pdf"
    assert provider.request_conversion_calls == []
    assert provider.download_calls == []
    assert dispatch_recorder.provider_markdown_calls == []
    assert dispatch_recorder.provider_conversion_calls == []
    assert not any(session.added for session in sessions)


@pytest.mark.asyncio
async def test_identifier_resolve_cleans_phantom_provider_duplicate(tmp_path):
    sessions = []
    cleanup_calls = []
    provider = _FakeProvider()
    existing = SimpleNamespace(id=uuid4(), filename="stale-provider.pdf")

    async def _missing_document(*_args, **_kwargs):
        return False

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        document_exists_fn=_missing_document,
        find_existing_source_document_fn=lambda *_args, **_kwargs: existing,
        cleanup_document_dependencies_fn=lambda session, document_id: cleanup_calls.append(
            (session, document_id)
        ),
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.resolve_identifiers(
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.results[0].status == "resolved"
    assert result.duplicate_count == 0
    assert cleanup_calls and cleanup_calls[0][1] == existing.id
    assert any(existing in session.deleted for session in sessions)
    assert provider.download_calls == []


@pytest.mark.asyncio
async def test_identifier_import_cleans_phantom_provider_duplicate_before_importing(tmp_path):
    sessions = []
    cleanup_calls = []
    created_documents = []
    provider = _FakeProvider()
    dispatch_recorder = _DispatchRecorder()
    existing = SimpleNamespace(id=uuid4(), filename="stale-provider.pdf")
    jobs = []

    async def _missing_document(*_args, **_kwargs):
        return False

    async def _create_document(user_sub, document):
        created_documents.append((user_sub, document))
        return {"success": True, "document_id": document.id}

    def _create_job(**kwargs):
        jobs.append(kwargs)
        return SimpleNamespace(job_id=f"job-{len(jobs)}")

    service = IdentifierImportService(
        upload_execution_service=dispatch_recorder,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=_create_document,
        create_job_fn=_create_job,
        document_exists_fn=_missing_document,
        delete_document_fn=lambda *_args, **_kwargs: None,
        find_existing_source_document_fn=lambda *_args, **_kwargs: existing,
        cleanup_document_dependencies_fn=lambda session, document_id: cleanup_calls.append(
            (session, document_id)
        ),
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.results[0].status == "imported"
    assert result.imported_count == 1
    assert result.duplicate_count == 0
    assert cleanup_calls and cleanup_calls[0][1] == existing.id
    assert any(existing in session.deleted for session in sessions)
    assert created_documents
    assert provider.download_calls == [
        {"artifact_id": "pdf-1", "request_bearer_token": "curator-token"}
    ]


@pytest.mark.asyncio
async def test_identifier_import_service_imports_pdf_when_markdown_is_missing(tmp_path):
    sessions = []
    created_documents = []
    provider = _FakeProvider(
        artifacts=(
            _source_artifact(artifact_id="pdf-1"),
            _converted_artifact(artifact_id="md-other", parent_artifact_id="pdf-other"),
        )
    )
    dispatch_recorder = _DispatchRecorder()
    jobs = []

    async def _create_document(user_sub, document):
        created_documents.append((user_sub, document))
        return {"success": True, "document_id": document.id}

    def _create_job(**kwargs):
        jobs.append(kwargs)
        return SimpleNamespace(job_id=f"job-{len(jobs)}")

    service = IdentifierImportService(
        upload_execution_service=dispatch_recorder,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=_create_document,
        create_job_fn=_create_job,
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=lambda *_args, **_kwargs: None,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.imported_count == 1
    assert result.results[0].status == "imported"
    assert result.results[0].source_provenance["viewer_mode"] == "local_pdf"
    assert "converted_artifact_id" not in result.results[0].source_provenance
    assert created_documents[0][1].source_provenance["viewer_mode"] == "local_pdf"

    added_records = [row for session in sessions for row in session.added]
    assert added_records[0].main_file.display_mode == "local_pdf"
    assert added_records[0].main_file.source_provider_pdf_artifact_id == "pdf-1"
    assert added_records[0].main_file.source_provider_converted_artifact_id is None
    assert added_records[0].main_file.source_import_status is None

    assert dispatch_recorder.provider_markdown_calls == []
    assert len(dispatch_recorder.upload_calls) == 1
    upload_request = dispatch_recorder.upload_calls[0]["request"]
    assert isinstance(upload_request, UploadExecutionRequest)
    assert upload_request.file_path.exists()
    assert provider.download_calls == [
        {"artifact_id": "pdf-1", "request_bearer_token": "curator-token"}
    ]


@pytest.mark.asyncio
async def test_identifier_import_service_queues_abc_conversion_when_markdown_is_pending(tmp_path):
    sessions = []
    created_documents = []
    source = _source_artifact(artifact_id="pdf-1")
    metadata = _provider_metadata_artifact()
    provider = _FakeConversionProvider(
        artifacts=(source, metadata),
        conversion_result=SourceConversionResult(
            provider="abc_literature",
            status=SourceConversionStatus.RUNNING,
            reference_curie="AGRKB:123",
            job_id="abc-job-1",
            per_file_progress=(
                {
                    "source": {
                        "display_name": "provider-paper.pdf",
                        "file_class": "main",
                        "referencefile_id": 12,
                    },
                    "converted": {
                        "display_name": "provider-paper_merged",
                        "file_class": "converted_merged_main",
                        "referencefile_id": None,
                    },
                    "figures": [
                        {
                            "display_name": "provider-paper_image_001",
                            "metadata_referencefile_id": "raw-bogus-meta",
                        }
                    ],
                    "status": "pending",
                    "error": None,
                },
            ),
        ),
    )
    provider.provider_id = "abc_literature"
    dispatch_recorder = _DispatchRecorder()
    jobs = []

    async def _create_document(user_sub, document):
        created_documents.append((user_sub, document))
        return {"success": True, "document_id": document.id}

    def _create_job(**kwargs):
        jobs.append(kwargs)
        return SimpleNamespace(job_id=f"job-{len(jobs)}")

    service = IdentifierImportService(
        upload_execution_service=dispatch_recorder,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=_create_document,
        create_job_fn=_create_job,
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=lambda *_args, **_kwargs: None,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.imported_count == 1
    assert result.results[0].status == "imported"
    assert result.results[0].source_provenance["provider"] == "abc_literature"
    assert "converted_artifact_id" not in result.results[0].source_provenance
    added_records = [row for session in sessions for row in session.added]
    assert added_records[0].source_provider == "abc_literature"
    assert added_records[0].main_file.source_provider_converted_artifact_id is None
    assert added_records[0].main_file.source_import_status == "pending"
    assert dispatch_recorder.upload_calls == []
    assert dispatch_recorder.provider_markdown_calls == []
    assert len(dispatch_recorder.provider_conversion_calls) == 1
    conversion_request = dispatch_recorder.provider_conversion_calls[0]["request"]
    assert isinstance(conversion_request, ProviderConversionExecutionRequest)
    assert conversion_request.reference == "AGRKB:123"
    assert conversion_request.source_artifact_id == "pdf-1"
    assert conversion_request.curator_token == "curator-token"
    assert conversion_request.figure_metadata_artifact_ids == (metadata.artifact_id,)


@pytest.mark.asyncio
async def test_identifier_import_service_rejects_missing_curator_token_before_provider_lookup():
    sessions = []
    provider_created = False

    def _provider_factory():
        nonlocal provider_created
        provider_created = True
        return _FakeProvider()

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_provider_factory,
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="   ",
        ),
    )

    assert result.requested_count == 1
    assert result.error_count == 1
    assert result.results[0].status == "error"
    assert result.results[0].error_code == "document_source_curator_token_unavailable"
    assert provider_created is False


@pytest.mark.asyncio
async def test_identifier_import_service_cleans_phantom_hash_duplicate():
    sessions = []
    cleanup_calls = []

    async def _missing_document(*_args, **_kwargs):
        return False

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        document_exists_fn=_missing_document,
        cleanup_document_dependencies_fn=lambda session, document_id: cleanup_calls.append(
            (session, document_id)
        ),
    )
    session = _FakeSession(sessions)
    existing = SimpleNamespace(id=uuid4())

    result = await service._resolve_phantom_duplicate(
        session,
        existing,
        user_sub="user-1",
    )

    assert result is None
    assert cleanup_calls == [(session, existing.id)]
    assert session.deleted == [existing]
    assert session.commits == 1


# The import, its resolve step and the file listing share one rule for "this paper can be imported".


def _gate_decision(status):
    reference = SourceReference(provider="fake_provider", reference_id="ref-123", reference_curie="AGRKB:123")
    candidate = ReferenceImportCandidate(reference=reference, source_artifact=_source_artifact(artifact_id="pdf-1"))
    return ReferenceImportDecision(
        status=status, provider="fake_provider", identifier="AGRKB:123", reference=reference, selected=candidate,
    )


class _ReachedDuplicateCheck(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("can_import", [True, False])
@pytest.mark.parametrize("step", ["import", "resolve"])
async def test_the_import_and_the_listing_read_one_can_import_rule(monkeypatch, tmp_path, can_import, step):
    """Flip ``ReferenceImportDecision.can_import`` alone: the import, its resolve step and the
    listing's whole-paper check all follow it, so they cannot disagree."""

    from fastapi import BackgroundTasks

    from src.lib.document_sources.file_listing import ListingRoute, _paper_refusal
    from src.lib.document_sources.file_reasons import FileReason

    monkeypatch.setattr(ReferenceImportDecision, "can_import", property(lambda self: can_import))
    # A status the rule would refuse on its own: only the shared predicate decides here.
    decision = _gate_decision(ReferenceImportDecisionStatus.NO_SOURCE_ARTIFACT)

    def duplicate_check(*_args, **_kwargs):
        raise _ReachedDuplicateCheck()

    sessions = []
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        reference_import_selector=AsyncMock(return_value=decision),
        find_existing_source_document_fn=duplicate_check,
        import_batch_limit_provider=lambda: 10,
    )
    context = DocumentSourceRequestContext(
        bearer_kind=ProviderBearerKind.CURATOR, provider_groups=("FBStaff",), authorized_group_ids=("FB",),
        curator_token="curator-token",
    )
    call = (
        service.import_identifiers(
            background_tasks=BackgroundTasks(), identifiers="123", user={"sub": "user-1"},
            document_source_context=context,
        )
        if step == "import"
        else service.resolve_identifiers(identifiers="123", user={"sub": "user-1"}, document_source_context=context)
    )
    try:
        result = await call
        reached_duplicate_check = False
        assert result.results[0].status == "error"
    except _ReachedDuplicateCheck:
        reached_duplicate_check = True

    async def not_in_library(_decision):
        return None

    reason, _ = await _paper_refusal(decision, ListingRoute.IDENTIFIER, not_in_library)
    assert reached_duplicate_check is can_import
    assert (reason is None) is can_import
    if not can_import:
        assert reason is FileReason.PAPER_NOT_IMPORTABLE


@pytest.mark.parametrize(
    "status",
    [value for name, value in vars(ReferenceImportDecisionStatus).items() if name.isupper()],
)
@pytest.mark.parametrize("selected", [True, False])
def test_can_import_is_ready_or_still_converting_with_a_selected_main(status, selected):
    decision = _gate_decision(status)
    if not selected:
        decision = ReferenceImportDecision(status=status, provider="fake_provider", identifier="AGRKB:123")
    expected = selected and status in (
        ReferenceImportDecisionStatus.READY, ReferenceImportDecisionStatus.CONVERSION_RUNNING,
    )
    assert decision.can_import is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["resolve", "import"])
@pytest.mark.parametrize("bearer_kind", [ProviderBearerKind.CURATOR, ProviderBearerKind.SERVICE])
async def test_resolve_reference_401_sentry_reporting_depends_on_bearer_kind(
    tmp_path, monkeypatch, step, bearer_kind,
):
    """ALL-1751 review: DocumentSourceLoginExpired stays quiet for curator bearers (user's own
    expired login) and reports one sanitized Sentry event for service bearers (broken machine
    reader token) across both dry-run resolve and import callers, keeping HTTP responses intact."""
    from src.lib.document_sources import identifier_import as module
    from src.lib.document_sources.models import DocumentSourceLoginExpired

    captures = []
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: captures.append((exc, kwargs)),
    )

    secret = "secret-service-token-abc999"

    class _UnauthorizedProvider(_FakeProvider):
        async def resolve_reference(self, identifier, *, request_bearer_token=None):
            raise DocumentSourceLoginExpired(f"ABC Literature reference lookup failed ({secret})")

    sessions = []
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_UnauthorizedProvider,
        create_document_fn=lambda *_args, **_kwargs: None,
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="unused"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=lambda *_args, **_kwargs: None,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    context = DocumentSourceRequestContext(
        bearer_kind=bearer_kind,
        provider_groups=("FBStaff",),
        authorized_group_ids=("FB",),
        curator_token=secret,
    )

    if step == "resolve":
        result = await service.resolve_identifiers(
            identifiers="PMID:123", user={"sub": "user-1"}, document_source_context=context,
        )
        expected_op = "source_resolve_failed"
    else:
        result = await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=context,
        )
        expected_op = "source_import_failed"

    assert result.error_count == 1
    assert result.results[0].status == "error"
    assert result.results[0].error_code == "document_source_unavailable"

    if bearer_kind is ProviderBearerKind.CURATOR:
        assert captures == []
    else:
        assert len(captures) == 1
        exc, kwargs = captures[0]
        assert kwargs["component"] == "identifier_import"
        assert kwargs["operation"] == expected_op
        assert kwargs["include_request"] is False
        assert secret not in repr((str(exc), kwargs))
        assert "PMID:123" not in repr((str(exc), kwargs))


@pytest.mark.asyncio
async def test_post_commit_import_compensation_cancelled_during_chunk_wipe_cleans_saved_pdf(
    monkeypatch, tmp_path,
):
    import asyncio
    from contextlib import contextmanager
    import threading
    from unittest.mock import MagicMock

    from src.lib.weaviate_client import documents as weaviate_docs

    wipe_entered = threading.Event()
    resume_wipe = threading.Event()
    events: list[str] = []

    @contextmanager
    def _session(*, caller_reports_failure):
        yield MagicMock()

    connection = MagicMock()
    connection.session.side_effect = _session
    chunks, papers = MagicMock(), MagicMock()

    def _delete_many(**_kwargs):
        wipe_entered.set()
        assert resume_wipe.wait(timeout=5)
        events.append("chunks")
        return SimpleNamespace(successful=0, matches=0, failed=0)

    def _delete_by_id(_doc_id):
        events.append("parent")
        return True

    chunks.data.delete_many.side_effect = _delete_many
    papers.data.delete_by_id.side_effect = _delete_by_id
    monkeypatch.setattr(weaviate_docs, "get_connection", lambda *, caller_reports_failure: connection)
    monkeypatch.setattr(weaviate_docs, "get_user_collections", lambda *_: (chunks, papers))

    sql_owner_deleted = False

    def _delete_sql_row(_user_id, _document_id, **_kwargs):
        nonlocal sql_owner_deleted
        sql_owner_deleted = True
        events.append("sql")
        return True

    monkeypatch.setattr(weaviate_docs, "_delete_sql_row", _delete_sql_row)

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            if sql_owner_deleted or not persisted_row_holder:
                return _ExecuteResult(None)
            return _ExecuteResult(persisted_row_holder[0])

    class _FailingDispatch(_DispatchRecorder):
        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

        async def dispatch_upload_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

    provider = _FakeProvider()
    service = IdentifierImportService(
        upload_execution_service=_FailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=weaviate_docs.delete_document,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    task = asyncio.create_task(
        service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )
    )
    try:
        assert await asyncio.to_thread(wipe_entered.wait, 5)
        # Saved PDF is already cleaned up before Weaviate/SQL ownership is removed.
        assert not list((tmp_path / "user-1").rglob("*.pdf"))
        task.cancel("cancelled during import compensation")
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        resume_wipe.set()

    with pytest.raises(asyncio.CancelledError, match="cancelled during import compensation"):
        await asyncio.wait_for(task, timeout=5)

    assert events == ["chunks", "parent", "sql"]
    assert sql_owner_deleted is True
    assert not list(tmp_path.rglob("*.pdf"))


@pytest.mark.asyncio
async def test_post_commit_import_compensation_retains_owner_on_persistent_unlink_failure(
    monkeypatch, tmp_path,
):
    import shutil

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    class _FailingDispatch(_DispatchRecorder):
        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

        async def dispatch_upload_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

    delete_document_mock = AsyncMock()
    monkeypatch.setattr(shutil, "rmtree", lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("locked")))

    provider = _FakeProvider()
    service = IdentifierImportService(
        upload_execution_service=_FailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: provider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=delete_document_mock,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with pytest.raises(RuntimeError, match="dispatch boom after commit"):
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )

    # Persistent unlink failure leaves the PDF on disk and retains BOTH Weaviate and SQL ownership.
    assert list(tmp_path.rglob("*.pdf"))
    delete_document_mock.assert_not_awaited()
    assert not any(session.deleted for session in sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_post_commit_import_compensation_retains_owner_on_incomplete_wipe(
    monkeypatch, tmp_path, cancelled,
):
    import asyncio
    from contextlib import contextmanager
    import threading
    from unittest.mock import MagicMock

    from src.lib.weaviate_client import documents as weaviate_docs

    wipe_entered = threading.Event()
    resume_wipe = threading.Event()

    @contextmanager
    def _session(*, caller_reports_failure):
        yield MagicMock()

    connection = MagicMock()
    connection.session.side_effect = _session
    chunks, papers = MagicMock(), MagicMock()

    def _delete_many(**_kwargs):
        wipe_entered.set()
        if cancelled:
            assert resume_wipe.wait(timeout=5)
        return SimpleNamespace(successful=0, matches=1, failed=1)

    chunks.data.delete_many.side_effect = _delete_many
    monkeypatch.setattr(weaviate_docs, "get_connection", lambda *, caller_reports_failure: connection)
    monkeypatch.setattr(weaviate_docs, "get_user_collections", lambda *_: (chunks, papers))
    delete_sql_row = MagicMock()
    monkeypatch.setattr(weaviate_docs, "_delete_sql_row", delete_sql_row)
    monkeypatch.setattr(weaviate_docs.runtime, "report_runtime_exception", MagicMock())

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    class _FailingDispatch(_DispatchRecorder):
        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

        async def dispatch_upload_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

    service = IdentifierImportService(
        upload_execution_service=_FailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=weaviate_docs.delete_document,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    coro = service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="PMID:123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    if cancelled:
        task = asyncio.create_task(coro)
        try:
            assert await asyncio.to_thread(wipe_entered.wait, 5)
            task.cancel("cancelled during incomplete compensation wipe")
            await asyncio.sleep(0.02)
            assert not task.done()
        finally:
            resume_wipe.set()
        with pytest.raises(asyncio.CancelledError, match="cancelled during incomplete compensation wipe"):
            await asyncio.wait_for(task, timeout=5)
    else:
        with pytest.raises(RuntimeError, match="dispatch boom after commit"):
            await coro

    # Incomplete wipe retains BOTH the Weaviate parent and the SQL owner for retry.
    papers.data.delete_by_id.assert_not_called()
    delete_sql_row.assert_not_called()
    assert not any(session.deleted for session in sessions)


@pytest.mark.asyncio
async def test_pre_commit_import_compensation_retains_weaviate_and_reports_on_persistent_unlink_failure(
    monkeypatch, tmp_path,
):
    import shutil
    from unittest.mock import Mock
    from src.lib.document_cleanup import runtime as cleanup_runtime
    from src.lib.observability.sentry import hash_sentry_identifier

    sessions: list[_FakeSession] = []

    class _CommitFailingSession(_FakeSession):
        def commit(self):
            raise RuntimeError("sql commit failed")

    delete_document_mock = AsyncMock()
    report_mock = Mock()
    created_doc_ids: list[str] = []

    async def _create_document(_user_sub, doc):
        created_doc_ids.append(str(doc.id))
        return {"success": True}

    monkeypatch.setattr(cleanup_runtime, "report_runtime_exception", report_mock)
    monkeypatch.setattr(
        shutil,
        "rmtree",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("locked")),
    )

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _CommitFailingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=_create_document,
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=delete_document_mock,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with pytest.raises(RuntimeError, match="sql commit failed"):
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )

    assert len(created_doc_ids) == 1
    doc_id = created_doc_ids[0]
    assert list(tmp_path.rglob("*.pdf"))
    delete_document_mock.assert_not_awaited()
    report_mock.assert_called_once()
    (err,) = report_mock.call_args.args
    assert err.__cause__ is None and err.__context__ is None
    assert report_mock.call_args.kwargs == {
        "component": "document_sources",
        "operation": "intake_compensation_file_cleanup_failed",
        "context": {
            "document_id_hash": hash_sentry_identifier(doc_id),
            "sql_committed": False,
            "weaviate_retained": True,
        },
        "fingerprint": ["intake_compensation_file_cleanup_failed", "document_sources", "pre_commit"],
        "include_request": False,
    }
    assert doc_id not in repr(report_mock.call_args)
    assert str(tmp_path) not in repr(report_mock.call_args)


@pytest.mark.asyncio
async def test_post_commit_import_compensation_fails_undispatched_job_and_holds_lock_during_wipe(
    monkeypatch, tmp_path,
):
    from src.lib.document_files.paper_lock import paper_lock_key

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    class _FailingDispatch(_DispatchRecorder):
        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

        async def dispatch_upload_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

    order: list[str] = []
    failed_jobs: list[dict] = []

    def _mark_failed(**kwargs):
        assert not _FakePaperLockConnection.held, (
            "undispatched job must be failed BEFORE acquiring paper_operation_lock"
        )
        failed_jobs.append(kwargs)
        order.append("mark_failed")

    def _get_active_job(**kwargs):
        assert _FakePaperLockConnection.held, "active-job check must run under paper lock"
        order.append("get_active_job")
        return None

    async def _delete_document(_user_sub, doc_id, *, connection=None):
        assert isinstance(connection, _FakePaperLockConnection)
        assert paper_lock_key(doc_id) in _FakePaperLockConnection.held
        assert not list(tmp_path.rglob("*.pdf"))
        order.append("delete_document")
        return {"success": True, "postgres_deleted": True}

    service = IdentifierImportService(
        upload_execution_service=_FailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-undispatched-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=_delete_document,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
        get_active_job_fn=_get_active_job,
        mark_job_failed_fn=_mark_failed,
    )

    with pytest.raises(RuntimeError, match="dispatch boom after commit"):
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )

    assert order == ["mark_failed", "get_active_job", "delete_document"]
    assert len(failed_jobs) == 1
    assert failed_jobs[0]["job_id"] == "job-undispatched-1"
    assert _FakePaperLockConnection.held == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["dispatch_failure", "cancelled"])
@pytest.mark.parametrize("reporter_broken", [False, True], ids=["reported", "reporter_failure"])
async def test_rejected_undispatched_job_write_reports_abort_and_retains_owner(
    monkeypatch, tmp_path, caplog, cancel, reporter_broken,
):
    import asyncio

    from src.lib.document_cleanup import runtime
    from src.lib.observability.sentry import hash_sentry_identifier

    dispatch_error = RuntimeError("private dispatch error")
    dispatch = _DispatchRecorder()
    dispatch.dispatch_provider_markdown_execution = AsyncMock(side_effect=dispatch_error)
    create_job = Mock(return_value=SimpleNamespace(job_id="private-job-id"))
    report = Mock(side_effect=RuntimeError("private reporter detail") if reporter_broken else None)
    monkeypatch.setattr(runtime, "report_runtime_exception", report)
    loop = asyncio.get_running_loop()

    def reject_write(*, job_id, **kwargs):
        assert job_id == "private-job-id"
        if cancel:
            loop.call_soon_threadsafe(import_task.cancel, "cancelled during terminal write")
        raise OSError("private status write detail")

    sessions: list[_FakeSession] = []
    delete_document = AsyncMock()
    paper_lock = Mock()
    service = IdentifierImportService(
        upload_execution_service=dispatch,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=create_job,
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=delete_document,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
        mark_job_failed_fn=reject_write,
        paper_operation_lock_fn=paper_lock,
    )
    import_task = asyncio.create_task(service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="PMID:123",
        user={"sub": "private-user"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="private-token",
        ),
    ))
    if cancel:
        with pytest.raises(asyncio.CancelledError, match="cancelled during terminal write"):
            await import_task
    else:
        with pytest.raises(RuntimeError) as raised:
            await import_task
        assert raised.value is dispatch_error

    paper_lock.assert_not_called()
    delete_document.assert_not_awaited()
    assert not any(session.deleted for session in sessions)
    assert list(tmp_path.rglob("*.pdf"))

    document_id = create_job.call_args.kwargs["document_id"]
    report.assert_called_once()
    (error,) = report.call_args.args
    assert str(error) == "Document intake compensation aborted"
    assert error.__cause__ is None and error.__context__ is None
    assert report.call_args.kwargs == {
        "component": "document_sources",
        "operation": "intake_compensation_aborted",
        "context": {
            "document_id_hash": hash_sentry_identifier(document_id),
            "step": "undispatched_job_mark_failed",
            "exception_type": "OSError",
        },
        "fingerprint": ["intake_compensation_aborted", "document_sources"],
        "include_request": False,
    }
    assert "private" not in caplog.text
    assert document_id not in caplog.text
    assert all(record.sentry_skip_event for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("competing_mode", ["lock_held", "active_job"])
async def test_post_commit_import_compensation_skips_when_competing_supplement_add_owns_paper(
    monkeypatch, tmp_path, competing_mode, caplog,
):
    from unittest.mock import Mock
    from src.lib.document_files.paper_lock import paper_lock_key
    from src.lib.observability import runtime

    report = Mock()
    monkeypatch.setattr(runtime, "report_runtime_exception", report)

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    created_doc_ids: list[str] = []

    async def _create_document(_user_sub, doc):
        created_doc_ids.append(str(doc.id))
        return {"success": True}

    def _fail_create_job(**kwargs):
        doc_id = str(kwargs["document_id"])
        if competing_mode == "lock_held":
            _FakePaperLockConnection.held.add(paper_lock_key(doc_id))
        raise RuntimeError("job row failed after commit")

    delete_document_mock = AsyncMock()

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=_create_document,
        create_job_fn=_fail_create_job,
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=delete_document_mock,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
        get_active_job_fn=(
            (lambda **_kwargs: SimpleNamespace(status="pending", metadata={"job_kind": "supplement_add"}))
            if competing_mode == "active_job"
            else (lambda **_kwargs: None)
        ),
    )

    try:
        with pytest.raises(RuntimeError, match="job row failed after commit"):
            await service.import_identifiers(
                background_tasks=BackgroundTasks(),
                identifiers="PMID:123",
                user={"sub": "user-1"},
                document_source_context=DocumentSourceRequestContext(
                    bearer_kind=ProviderBearerKind.CURATOR,
                    provider_groups=("FBStaff",),
                    authorized_group_ids=("FB",),
                    curator_token="curator-token",
                ),
            )
    finally:
        if competing_mode == "lock_held" and created_doc_ids:
            _FakePaperLockConnection.held.discard(paper_lock_key(created_doc_ids[0]))

    assert list(tmp_path.rglob("*.pdf"))
    delete_document_mock.assert_not_awaited()
    assert not any(session.deleted for session in sessions)
    report.assert_not_called()
    assert not caplog.records


@pytest.mark.asyncio
async def test_post_commit_import_compensation_drains_undispatched_job_failure_on_cancel_before_lock(
    monkeypatch, tmp_path,
):
    import asyncio
    import threading

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    class _FailingDispatch(_DispatchRecorder):
        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

        async def dispatch_upload_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

    mark_entered = threading.Event()
    resume_mark = threading.Event()
    marked_jobs: list[str] = []
    lock_acquired = False

    def _blocking_mark_failed(**kwargs):
        mark_entered.set()
        assert resume_mark.wait(timeout=5)
        marked_jobs.append(kwargs["job_id"])

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _recording_lock(_doc_id):
        nonlocal lock_acquired
        lock_acquired = True
        yield None

    service = IdentifierImportService(
        upload_execution_service=_FailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-cancel-before-lock"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=AsyncMock(),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
        mark_job_failed_fn=_blocking_mark_failed,
        paper_operation_lock_fn=_recording_lock,
    )

    task = asyncio.create_task(
        service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )
    )
    try:
        assert await asyncio.to_thread(mark_entered.wait, 5)
        task.cancel("cancelled while failing undispatched job")
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        resume_mark.set()

    with pytest.raises(asyncio.CancelledError, match="cancelled while failing undispatched job"):
        await asyncio.wait_for(task, timeout=5)

    assert marked_jobs == ["job-cancel-before-lock"]
    assert lock_acquired is False


@pytest.mark.asyncio
async def test_pre_commit_import_compensation_handles_stat_permission_error(monkeypatch, tmp_path):
    from pathlib import Path as RealPath
    from unittest.mock import Mock
    from src.lib.document_cleanup import runtime as cleanup_runtime

    sessions: list[_FakeSession] = []

    class _CommitFailingSession(_FakeSession):
        def commit(self):
            raise RuntimeError("sql commit failed")

    delete_document_mock = AsyncMock()
    report_mock = Mock()
    monkeypatch.setattr(cleanup_runtime, "report_runtime_exception", report_mock)

    orig_exists = RealPath.exists

    def _deny_pdf_exists(self):
        if self.suffix == ".pdf":
            raise PermissionError("cannot stat pdf parent")
        return orig_exists(self)

    monkeypatch.setattr(RealPath, "exists", _deny_pdf_exists)

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _CommitFailingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=delete_document_mock,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with pytest.raises(RuntimeError, match="sql commit failed"):
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )

    delete_document_mock.assert_not_awaited()
    report_mock.assert_called_once()
    assert report_mock.call_args.kwargs["operation"] == "intake_compensation_file_cleanup_failed"
    assert report_mock.call_args.kwargs["include_request"] is False


@pytest.mark.asyncio
async def test_post_commit_import_compensation_removes_live_renamed_sql_file_snapshot(tmp_path):
    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    renamed_rel = "user-1/renamed_dir/renamed_paper.pdf"

    class _RenamingFailingDispatch(_DispatchRecorder):
        async def _rename_and_fail(self, request):
            # Simulate a concurrent rename updating the live PDFDocumentFile row & path on disk.
            target = tmp_path / renamed_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            request.file_path.replace(target)
            persisted_row_holder[0].files[0].file_path = renamed_rel
            raise RuntimeError("dispatch boom after rename")

        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            await self._rename_and_fail(request)

        async def dispatch_upload_execution(self, *, background_tasks, request):
            await self._rename_and_fail(request)

    delete_document_mock = AsyncMock(return_value={"success": True, "postgres_deleted": True})
    service = IdentifierImportService(
        upload_execution_service=_RenamingFailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=delete_document_mock,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with pytest.raises(RuntimeError, match="dispatch boom after rename"):
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )

    assert not (tmp_path / renamed_rel).exists()
    assert not list(tmp_path.rglob("*.pdf"))
    delete_document_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_commit_import_compensation_reports_one_sanitized_sentry_event_when_delete_document_sql_fails(
    monkeypatch, tmp_path,
):
    from contextlib import contextmanager
    from unittest.mock import MagicMock, Mock
    from src.lib.document_cleanup import runtime as cleanup_runtime
    from src.lib.observability.sentry import hash_sentry_identifier
    from src.lib.weaviate_client import documents as weaviate_docs

    @contextmanager
    def _session(*, caller_reports_failure):
        yield MagicMock()

    w_conn = MagicMock()
    w_conn.session.side_effect = _session
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=0, matches=0, failed=0)
    papers.data.delete_by_id.return_value = True
    monkeypatch.setattr(weaviate_docs, "get_connection", lambda *, caller_reports_failure: w_conn)
    monkeypatch.setattr(weaviate_docs, "get_user_collections", lambda *_: (chunks, papers))

    secret_detail = "private-import-sql-failure-detail"
    sql_delete_calls = 0

    def _failing_sql_row(*_args, **_kwargs):
        nonlocal sql_delete_calls
        assert isinstance(_kwargs.get("connection"), _FakePaperLockConnection)
        sql_delete_calls += 1
        raise RuntimeError(secret_detail)

    monkeypatch.setattr(weaviate_docs, "_delete_sql_row", _failing_sql_row)
    report_mock = Mock()
    monkeypatch.setattr(cleanup_runtime, "report_runtime_exception", report_mock)

    sessions: list[_FakeSession] = []
    persisted_row_holder: list[object] = []

    class _TrackingSession(_FakeSession):
        def add(self, row):
            super().add(row)
            persisted_row_holder.append(row)

        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(persisted_row_holder[0] if persisted_row_holder else None)

    class _FailingDispatch(_DispatchRecorder):
        async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

        async def dispatch_upload_execution(self, *, background_tasks, request):
            raise RuntimeError("dispatch boom after commit")

    created_doc_ids: list[str] = []

    async def _create_document(_user_sub, doc):
        created_doc_ids.append(str(doc.id))
        return {"success": True}

    service = IdentifierImportService(
        upload_execution_service=_FailingDispatch(),
        session_factory=lambda: _TrackingSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=_create_document,
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=weaviate_docs.delete_document,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with pytest.raises(RuntimeError, match="dispatch boom after commit"):
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )

    assert len(created_doc_ids) == 1
    doc_id = created_doc_ids[0]
    assert sql_delete_calls == 1
    assert not any(session.deleted for session in sessions)
    report_mock.assert_called_once()
    assert report_mock.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "paper_delete_sql_cleanup_failed",
        "context": {
            "document_id_hash": hash_sentry_identifier(doc_id),
            "exception_type": "RuntimeError",
        },
        "fingerprint": ["paper_delete_sql_cleanup_failed", "weaviate_client", "RuntimeError"],
        "include_request": False,
    }
    assert doc_id not in repr(report_mock.call_args)
    assert secret_detail not in repr(report_mock.call_args)


@pytest.mark.asyncio
async def test_committed_import_compensation_cancel_before_file_removal_submission_aborts_cleanly(
    tmp_path, monkeypatch,
):
    """Cancellation arriving after create_task schedules compensation but before file-worker submission deletes nothing."""
    import asyncio
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock
    from uuid import uuid4

    doc_id = str(uuid4())
    staged_dir = tmp_path / "user-1" / doc_id
    staged_dir.mkdir(parents=True)
    staged_pdf = staged_dir / "paper.pdf"
    staged_pdf.write_bytes(b"%PDF-1.7\n")

    lock_events: list[str] = []
    file_removal_calls = 0
    delete_doc_mock = AsyncMock()
    sql_delete_calls = 0

    @asynccontextmanager
    async def _lock(_doc_id):
        lock_events.append("acquired")
        try:
            yield object()
        finally:
            lock_events.append("released")

    service = IdentifierImportService(
        upload_execution_service=MagicMock(),
        session_factory=lambda: _FakeSession(),
        storage_path_provider=lambda: tmp_path,
        delete_document_fn=delete_doc_mock,
        paper_operation_lock_fn=_lock,
        get_active_job_fn=lambda **_kw: None,
    )

    def _unexpected_file_removal(**_kw):
        nonlocal file_removal_calls
        file_removal_calls += 1
        return True

    def _unexpected_sql_delete(**_kw):
        nonlocal sql_delete_calls
        sql_delete_calls += 1

    monkeypatch.setattr(service, "_remove_committed_paper_files", _unexpected_file_removal)
    monkeypatch.setattr(service, "_delete_committed_sql_row", _unexpected_sql_delete)

    task_holder: list[asyncio.Task] = []
    real_create_task = asyncio.create_task
    cancelled_at_guarded = False

    def _cancel_on_guarded_schedule(coro, *args, **kwargs):
        nonlocal cancelled_at_guarded
        created = real_create_task(coro, *args, **kwargs)
        if getattr(coro, "__name__", None) == "_guarded" and not cancelled_at_guarded and task_holder:
            cancelled_at_guarded = True
            task_holder[0].cancel("cancelled before file-worker submission")
        return created

    monkeypatch.setattr("src.lib.document_cleanup.asyncio.create_task", _cancel_on_guarded_schedule)

    comp_task = real_create_task(
        service._compensate_partial_import(
            user_sub="user-1",
            document_id=doc_id,
            saved_path=staged_pdf,
            weaviate_document_created=True,
            sql_record_committed=True,
        )
    )
    task_holder.append(comp_task)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(comp_task, timeout=5)

    assert cancelled_at_guarded is True
    assert file_removal_calls == 0
    assert delete_doc_mock.await_count == 0
    assert sql_delete_calls == 0
    assert staged_pdf.exists()
    assert lock_events == ["acquired", "released"]


@pytest.mark.asyncio
async def test_duplicate_identifier_import_staged_cleanup_failure_reports_sanitized_sentry_event(
    tmp_path, monkeypatch,
):
    """Duplicate-paper staged cleanup failure during identifier import reports once via sanitized Sentry reporter."""
    from unittest.mock import MagicMock, Mock
    from uuid import uuid4
    from src.lib.document_sources import identifier_import as module

    existing_doc = SimpleNamespace(id=uuid4(), filename="existing.pdf")
    report_mock = Mock(return_value=True)
    monkeypatch.setattr("src.lib.document_cleanup.runtime.report_runtime_exception", report_mock)
    monkeypatch.setattr(module, "_cleanup_saved_pdf", lambda *_a, **_kw: False)

    class _DupSession:
        def execute(self, *_a, **_kw):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: existing_doc))

        def rollback(self):
            pass

        def close(self):
            pass

    service = IdentifierImportService(
        upload_execution_service=MagicMock(),
        session_factory=lambda: _DupSession(),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=_FakeProvider,
        create_document_fn=AsyncMock(return_value={"success": True}),
        document_exists_fn=AsyncMock(return_value=True),
        find_existing_source_document_fn=lambda *_a, **_kw: None,
        import_batch_limit_provider=lambda: 10,
    )

    response = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="PMID:123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert response.results[0].status == "duplicate"
    report_mock.assert_called_once()
    kwargs = report_mock.call_args.kwargs
    assert kwargs["component"] == "document_sources"
    assert kwargs["operation"] == "intake_compensation_file_cleanup_failed"
    assert kwargs["context"]["sql_committed"] is False
    assert kwargs["context"]["weaviate_retained"] is False
    assert kwargs["context"]["document_id_hash"].startswith("sha256:")
    assert kwargs["fingerprint"] == [
        "intake_compensation_file_cleanup_failed",
        "document_sources",
        "pre_commit",
    ]
    assert kwargs["include_request"] is False
    assert str(existing_doc.id) not in repr(report_mock.call_args)


class TestIntakeCompensation(IntakeCompensationContract):
    component = "document_sources"

    async def run_intake(self, tmp_path, **dependencies):
        service = IdentifierImportService(
            upload_execution_service=_DispatchRecorder(),
            storage_path_provider=lambda: tmp_path,
            principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
            provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
            provider_factory=_FakeProvider,
            find_existing_source_document_fn=lambda *_args, **_kwargs: None,
            import_batch_limit_provider=lambda: 10,
            **dependencies,
        )
        await service.import_identifiers(
            background_tasks=BackgroundTasks(),
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )


def _assert_sanitized_provider_close_report(
    capture_call: tuple[Exception, dict],
    *,
    expected_operation: str,
    expected_exception_type: str,
    forbidden_substrings: tuple[str, ...],
) -> None:
    exc, kwargs = capture_call
    assert isinstance(exc, RuntimeError)
    assert str(exc) == "Document-source provider close failed"
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert kwargs == {
        "component": "identifier_import",
        "operation": expected_operation,
        "level": "warning",
        "context": {"exception_type": expected_exception_type},
        "fingerprint": [expected_operation, expected_exception_type],
        "include_request": False,
    }
    serialized = repr(capture_call)
    for forbidden in forbidden_substrings:
        assert forbidden not in serialized


class _TaskAttachingDispatchRecorder(_DispatchRecorder):
    def __init__(self, executed: list[str]):
        super().__init__()
        self._executed = executed

    async def dispatch_provider_markdown_execution(self, *, background_tasks, request):
        await super().dispatch_provider_markdown_execution(
            background_tasks=background_tasks,
            request=request,
        )
        background_tasks.add_task(self._executed.append, request.document_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_broken", [False, True], ids=["reporter_ok", "reporter_broken"])
async def test_import_identifiers_preserves_committed_result_and_background_tasks_when_normalization_close_fails(
    tmp_path,
    monkeypatch,
    caplog,
    reporter_broken: bool,
):
    from src.lib.document_sources import identifier_import as module

    close_secret = "private-close-url-secret-token"
    curator_token = "curator-secret-bearer-token"
    captures: list[tuple[Exception, dict]] = []

    def _capture(exc, **kwargs):
        captures.append((exc, kwargs))
        if reporter_broken:
            raise RuntimeError("private-reporter-boom")
        return True

    monkeypatch.setattr(module, "report_runtime_exception", _capture)

    normalization_provider = _FakeProvider()
    item_provider = _FakeProvider()

    async def _failing_norm_aclose():
        normalization_provider.closed = True
        raise OSError(f"close failed for {close_secret} PMID:123")

    normalization_provider.aclose = _failing_norm_aclose
    providers = iter((normalization_provider, item_provider))

    executed_tasks: list[str] = []
    dispatch = _TaskAttachingDispatchRecorder(executed_tasks)
    background_tasks = BackgroundTasks()
    sessions: list[_FakeSession] = []

    service = IdentifierImportService(
        upload_execution_service=dispatch,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: next(providers),
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=AsyncMock(return_value={"success": True}),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with caplog.at_level("WARNING", logger=module.logger.name):
        result = await service.import_identifiers(
            background_tasks=background_tasks,
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token=curator_token,
            ),
        )

    assert result.requested_count == 1
    assert result.imported_count == 1
    assert result.error_count == 0
    assert result.results[0].status == "imported"
    assert normalization_provider.closed is True
    assert item_provider.closed is True
    assert len(background_tasks.tasks) == 1
    await background_tasks()
    assert executed_tasks == [result.results[0].document_id]

    assert len(captures) == 1
    forbidden = (close_secret, curator_token, "PMID:123", "private-reporter-boom")
    _assert_sanitized_provider_close_report(
        captures[0],
        expected_operation="source_import_normalization_provider_close_failed",
        expected_exception_type="OSError",
        forbidden_substrings=forbidden,
    )
    warnings = [r for r in caplog.records if r.name == module.logger.name and r.levelname == "WARNING"]
    assert len(warnings) == (2 if reporter_broken else 1)
    assert all(getattr(r, "sentry_skip_event", False) is True for r in warnings)
    assert all(text not in r.getMessage() for r in warnings for text in forbidden)


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_broken", [False, True], ids=["reporter_ok", "reporter_broken"])
async def test_resolve_identifiers_preserves_result_when_normalization_close_fails(
    tmp_path,
    monkeypatch,
    caplog,
    reporter_broken: bool,
):
    from src.lib.document_sources import identifier_import as module

    close_secret = "private-resolve-close-detail"
    curator_token = "curator-resolve-secret-token"
    captures: list[tuple[Exception, dict]] = []

    def _capture(exc, **kwargs):
        captures.append((exc, kwargs))
        if reporter_broken:
            raise RuntimeError("private-reporter-boom")
        return True

    monkeypatch.setattr(module, "report_runtime_exception", _capture)

    normalization_provider = _FakeProvider()
    item_provider = _FakeProvider()

    async def _failing_norm_aclose():
        normalization_provider.closed = True
        raise RuntimeError(f"resolve close error {close_secret}")

    normalization_provider.aclose = _failing_norm_aclose
    providers = iter((normalization_provider, item_provider))

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: next(providers),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    with caplog.at_level("WARNING", logger=module.logger.name):
        result = await service.resolve_identifiers(
            identifiers="PMID:123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token=curator_token,
            ),
        )

    assert result.requested_count == 1
    assert result.error_count == 0
    assert result.results[0].status == "resolved"
    assert normalization_provider.closed is True
    assert item_provider.closed is True

    assert len(captures) == 1
    forbidden = (close_secret, curator_token, "PMID:123", "private-reporter-boom")
    _assert_sanitized_provider_close_report(
        captures[0],
        expected_operation="source_resolve_normalization_provider_close_failed",
        expected_exception_type="RuntimeError",
        forbidden_substrings=forbidden,
    )
    warnings = [r for r in caplog.records if r.name == module.logger.name and r.levelname == "WARNING"]
    assert len(warnings) == (2 if reporter_broken else 1)
    assert all(getattr(r, "sentry_skip_event", False) is True for r in warnings)
    assert all(text not in r.getMessage() for r in warnings for text in forbidden)


@pytest.mark.asyncio
@pytest.mark.parametrize("import_mode", [True, False], ids=["import", "resolve"])
async def test_provider_close_failure_during_primary_error_preserves_primary_exception(
    tmp_path,
    monkeypatch,
    import_mode: bool,
):
    from src.lib.document_sources import identifier_import as module

    captures: list[tuple[Exception, dict]] = []
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: captures.append((exc, kwargs)) or True,
    )

    normalization_provider = _FakeProvider()
    item_provider = _FakeProvider()

    async def _failing_norm_aclose():
        normalization_provider.closed = True
        raise OSError("private-norm-close-failure")

    async def _failing_item_aclose():
        item_provider.closed = True
        raise ConnectionError("private-item-close-failure")

    normalization_provider.aclose = _failing_norm_aclose
    item_provider.aclose = _failing_item_aclose
    providers = iter((normalization_provider, item_provider))

    async def _primary_boom(**_kwargs):
        raise ValueError("primary selector boom")

    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: next(providers),
        reference_import_selector=_primary_boom,
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    common_kwargs = dict(
        identifiers="PMID:123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    with pytest.raises(ValueError, match="primary selector boom"):
        if import_mode:
            await service.import_identifiers(background_tasks=BackgroundTasks(), **common_kwargs)
        else:
            await service.resolve_identifiers(**common_kwargs)

    assert item_provider.closed is True
    assert normalization_provider.closed is True
    assert len(captures) == 2
    _assert_sanitized_provider_close_report(
        captures[0],
        expected_operation=(
            "source_import_provider_close_failed"
            if import_mode
            else "source_resolve_provider_close_failed"
        ),
        expected_exception_type="ConnectionError",
        forbidden_substrings=("private-item-close-failure", "curator-token", "PMID:123"),
    )
    _assert_sanitized_provider_close_report(
        captures[1],
        expected_operation=(
            "source_import_normalization_provider_close_failed"
            if import_mode
            else "source_resolve_normalization_provider_close_failed"
        ),
        expected_exception_type="OSError",
        forbidden_substrings=("private-norm-close-failure", "curator-token", "PMID:123"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("import_mode", [True, False], ids=["import", "resolve"])
async def test_per_item_provider_close_failure_reports_sanitized_event_without_dropping_result(
    tmp_path,
    monkeypatch,
    caplog,
    import_mode: bool,
):
    from src.lib.document_sources import identifier_import as module

    close_secret = "private-per-item-close-detail"
    curator_token = "curator-per-item-secret"
    captures: list[tuple[Exception, dict]] = []
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: captures.append((exc, kwargs)) or True,
    )

    normalization_provider = _FakeProvider()
    item_provider = _FakeProvider()

    async def _failing_item_aclose():
        item_provider.closed = True
        raise OSError(f"item close failed: {close_secret}")

    item_provider.aclose = _failing_item_aclose
    providers = iter((normalization_provider, item_provider))

    executed_tasks: list[str] = []
    dispatch = _TaskAttachingDispatchRecorder(executed_tasks)
    background_tasks = BackgroundTasks()

    service = IdentifierImportService(
        upload_execution_service=dispatch,
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: next(providers),
        create_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-1"),
        document_exists_fn=AsyncMock(return_value=False),
        delete_document_fn=AsyncMock(return_value={"success": True}),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )

    common_kwargs = dict(
        identifiers="PMID:123",
        user={"sub": "user-1"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token=curator_token,
        ),
    )

    with caplog.at_level("WARNING", logger=module.logger.name):
        if import_mode:
            result = await service.import_identifiers(
                background_tasks=background_tasks,
                **common_kwargs,
            )
        else:
            result = await service.resolve_identifiers(**common_kwargs)

    assert item_provider.closed is True
    assert normalization_provider.closed is True
    assert result.requested_count == 1
    assert result.error_count == 0
    if import_mode:
        assert result.imported_count == 1
        assert result.results[0].status == "imported"
        assert len(background_tasks.tasks) == 1
        await background_tasks()
        assert executed_tasks == [result.results[0].document_id]
    else:
        assert result.results[0].status == "resolved"

    assert len(captures) == 1
    forbidden = (close_secret, curator_token, "PMID:123")
    _assert_sanitized_provider_close_report(
        captures[0],
        expected_operation=(
            "source_import_provider_close_failed"
            if import_mode
            else "source_resolve_provider_close_failed"
        ),
        expected_exception_type="OSError",
        forbidden_substrings=forbidden,
    )
    warnings = [r for r in caplog.records if r.name == module.logger.name and r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert getattr(warnings[0], "sentry_skip_event", False) is True
    assert all(text not in warnings[0].getMessage() for text in forbidden)


@pytest.mark.asyncio
async def test_mixed_batch_limits_downloads_and_jobs_and_drains_peers_after_failure(tmp_path, monkeypatch):
    import asyncio
    from src.lib.pdf_jobs.upload_execution_service import UploadExecutionService

    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_CONCURRENCY", "2")
    monkeypatch.setattr("src.lib.observability.cost_context.execution_context", lambda **fields: fields)
    last_download = asyncio.Event()
    release_first_download = asyncio.Event()
    providers = []
    downloading = set()
    download_peak = 0

    class Provider(_FakeProvider):
        def __init__(self):
            super().__init__()
            providers.append(self)

        async def download_artifact(self, artifact_id, **kwargs):
            nonlocal download_peak
            downloading.add(artifact_id)
            download_peak = max(download_peak, len(downloading))
            try:
                if artifact_id == "pdf-1":
                    await release_first_download.wait()
                if artifact_id == "pdf-5":
                    last_download.set()
                await asyncio.sleep(0)
                if artifact_id == "pdf-4":
                    raise DocumentSourceAccessDenied("denied")
                return f"%PDF-{artifact_id}".encode()
            finally:
                downloading.remove(artifact_id)

    async def select_paper(*, identifier, **kwargs):
        paper = identifier.removeprefix("PMID:")
        reference = SourceReference(provider="fake_provider", reference_id=paper)
        candidate = ReferenceImportCandidate(
            reference=reference,
            source_artifact=_source_artifact(artifact_id=f"pdf-{paper}"),
            converted_artifact=_converted_artifact(artifact_id=f"md-{paper}") if paper in {"3", "5"} else None,
        )
        return ReferenceImportDecision(
            status=(ReferenceImportDecisionStatus.CONVERSION_RUNNING if paper == "2"
                    else ReferenceImportDecisionStatus.READY),
            provider=reference.provider, identifier=identifier, reference=reference, selected=candidate,
        )

    active_jobs = set()
    job_peak = 0
    finished = []
    release_pdfx = asyncio.Event()
    release_conversion = asyncio.Event()
    conversion_failed = asyncio.Event()
    heartbeat_seen = asyncio.Event()
    touched = []
    loop = asyncio.get_running_loop()

    def touch(*, job_ids):
        touched.append(job_ids)
        loop.call_soon_threadsafe(heartbeat_seen.set)
        return len(job_ids)

    last_ready = asyncio.Event()
    sessions = []
    created_jobs = []

    def create_job(**values):
        created_jobs.append(values)
        return SimpleNamespace(job_id=str(len(created_jobs)))

    async def execute(request):
        nonlocal job_peak
        active_jobs.add(request.job_id)
        job_peak = max(job_peak, len(active_jobs))
        try:
            if isinstance(request, ProviderMarkdownExecutionRequest):
                await heartbeat_seen.wait()
                if request.converted_artifact_id == "md-5":
                    last_ready.set()
            elif isinstance(request, ProviderConversionExecutionRequest):
                await release_conversion.wait()
                conversion_failed.set()
                raise RuntimeError("conversion worker failed")
            else:
                await release_pdfx.wait()
            finished.append(request.job_id)
        finally:
            active_jobs.remove(request.job_id)

    execution = UploadExecutionService(pipeline_tracker=AsyncMock())
    monkeypatch.setattr(execution, "_execute_upload_unbounded", execute)
    monkeypatch.setattr(execution, "_execute_provider_conversion_bounded", execute)
    monkeypatch.setattr(execution, "_execute_provider_markdown_bounded", execute)
    monkeypatch.setattr("src.lib.pdf_jobs.service.touch_pending_jobs", touch)
    service = IdentifierImportService(
        upload_execution_service=execution,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=Mock(side_effect=Provider),
        reference_import_selector=select_paper,
        create_document_fn=AsyncMock(),
        create_job_fn=create_job,
        find_existing_source_document_fn=lambda *args, **kwargs: None,
    )
    background = BackgroundTasks()
    importing = asyncio.create_task(service.import_identifiers(
        background_tasks=background, identifiers="1,2,3,4,5", user={"sub": "curator"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR, curator_token="token",
            provider_groups=(), authorized_group_ids=(),
        ),
    ))
    try:
        await asyncio.wait_for(last_download.wait(), timeout=3)
    finally:
        release_first_download.set()
        result = await asyncio.wait_for(importing, timeout=3)
    assert download_peak == 2
    assert [item.identifier for item in result.results] == ["1", "2", "3", "4", "5"]
    assert [item.job_id for item in result.results] == ["1", "2", "3", None, "4"]
    assert result.results[3].error_code == "document_source_access_denied"
    assert (result.imported_count, result.error_count) == (4, 1)
    assert len(providers) == 6 and all(provider.closed for provider in providers)
    assert len({job["document_id"] for job in created_jobs}) == 4
    assert all(session.closed for session in sessions)

    running = asyncio.create_task(background())
    try:
        await asyncio.wait_for(last_ready.wait(), timeout=3)
        assert finished == ["3", "4"]
        release_conversion.set()
        await asyncio.wait_for(conversion_failed.wait(), timeout=3)
        assert active_jobs == {"1"}
    finally:
        release_conversion.set()
        release_pdfx.set()
        with pytest.raises(RuntimeError, match="conversion worker failed"):
            await asyncio.wait_for(running, timeout=3)
    assert finished == ["3", "4", "1"]
    assert job_peak == 2
    assert touched[0] == ("1", "2")


@pytest.mark.asyncio
@pytest.mark.parametrize("match", ["source", "pdf_hash"])
async def test_overlapping_aliases_keep_first_document_and_job(tmp_path, monkeypatch, match):
    import asyncio
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_CONCURRENCY", "2")
    later_downloaded = asyncio.Event()
    sessions = []
    created_jobs = []

    def committed():
        return next((row for session in sessions if session.commits for row in session.added), None)

    class Session(_FakeSession):
        def execute(self, *args, **kwargs):
            return _ExecuteResult(committed() if match == "pdf_hash" else None)

    class First(_FakeProvider):
        async def download_artifact(self, *args, **kwargs):
            await asyncio.wait_for(later_downloaded.wait(), timeout=3)
            return b"%PDF-same"

    class Second(_FakeProvider):
        async def download_artifact(self, *args, **kwargs):
            later_downloaded.set()
            if match == "source":
                raise DocumentSourceAccessDenied("duplicate does not need a second download")
            return b"%PDF-same"

    def create_job(**values):
        created_jobs.append(values)
        return SimpleNamespace(job_id="only-job")

    providers = [_FakeProvider(), First(), Second()]
    service = IdentifierImportService(
        upload_execution_service=AsyncMock(),
        session_factory=lambda: Session(sessions),
        storage_path_provider=lambda: tmp_path,
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=Mock(side_effect=providers),
        create_document_fn=AsyncMock(),
        document_exists_fn=AsyncMock(return_value=True),
        create_job_fn=create_job,
        find_existing_source_document_fn=lambda *args, **kwargs: committed() if match == "source" else None,
    )
    result = await service.import_identifiers(
        background_tasks=BackgroundTasks(), identifiers="123,PMID:123", user={"sub": "curator"},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR, curator_token="token",
            provider_groups=("FBStaff",), authorized_group_ids=("FB",),
        ),
    )
    first, second = result.results
    assert [first.status, second.status] == ["imported", "duplicate"]
    assert first.document_id == second.existing_document_id == created_jobs[0]["document_id"]
    assert (result.imported_count, result.duplicate_count, result.error_count) == (1, 1, 0)
    assert len(created_jobs) == 1
    assert list((tmp_path / "curator").iterdir()) == [tmp_path / "curator" / first.document_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_broken", [False, True])
async def test_concurrent_preparation_reports_only_discarded_server_errors(monkeypatch, caplog, reporter_broken):
    import asyncio
    from src.lib.document_sources import identifier_import as module

    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_CONCURRENCY", "7")
    all_started = asyncio.Event()
    primary = OSError("private database parameters")
    secondary = RuntimeError("private provider response")
    previously_captured = RuntimeError("previously captured")
    monkeypatch.setattr(previously_captured, "_ai_curation_sentry_captured", True, raising=False)
    failures = {
        "PMID:2": secondary,
        "PMID:3": secondary,
        "PMID:4": module.IdentifierImportValidationError("private invalid input"),
        "PMID:5": previously_captured,
        "PMID:6": ValueError("private selector failure"),
    }

    async def select_paper(*, identifier, **kwargs):
        if identifier == "PMID:1":
            await all_started.wait()
            raise primary
        if identifier == "PMID:7":
            all_started.set()
            await asyncio.Future()  # Cancelled when the first paper fails.
        raise failures[identifier]

    capture = Mock(side_effect=OSError("private reporter detail") if reporter_broken else None)
    monkeypatch.setattr(module, "report_runtime_exception", capture)
    service = IdentifierImportService(
        upload_execution_service=AsyncMock(),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=Mock(side_effect=_FakeProvider),
        reference_import_selector=select_paper,
    )
    with pytest.raises(OSError) as raised:
        await asyncio.wait_for(service.import_identifiers(
            background_tasks=BackgroundTasks(), identifiers="1,2,3,4,5,6,7",
            user={"sub": "private curator"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR, curator_token="private token",
                provider_groups=(), authorized_group_ids=(),
            ),
        ), timeout=3)

    assert raised.value is primary
    assert capture.call_count == 2
    for call, exception_type in zip(capture.call_args_list, ("RuntimeError", "ValueError"), strict=True):
        sanitized, = call.args
        assert str(sanitized) == "Concurrent identifier import preparation failed"
        assert sanitized.__traceback__ is not None
        assert sanitized.__cause__ is sanitized.__context__ is None
        assert call.kwargs == {
            "component": "identifier_import",
            "operation": "source_import_peer_preparation_failed",
            "context": {"exception_type": exception_type},
            "include_request": False,
        }
    assert "private" not in repr(capture.call_args_list)
    assert "private" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("index_present", [True, False])
async def test_identifier_duplicate_verification_succeeds_with_one_connection_pool(
    tmp_path, monkeypatch, index_present,
):
    """Default duplicate verification checks Weaviate directly without a nested SQL checkout."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock
    from sqlalchemy.pool import QueuePool
    from src.lib.weaviate_client import documents as weaviate_docs

    pool = QueuePool(lambda: object(), pool_size=1, max_overflow=0, timeout=0.05)

    class _PooledFakeSession(_FakeSession):
        def __init__(self, tracker):
            super().__init__(tracker)
            self._conn = pool.connect()

        def close(self):
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            super().close()

    def _pooled_get_db():
        conn = pool.connect()
        try:
            yield MagicMock()
        finally:
            conn.close()

    @contextmanager
    def _weaviate_session(*, caller_reports_failure=False):
        assert caller_reports_failure is True
        yield MagicMock()

    existing = SimpleNamespace(id=uuid4(), filename="indexed-paper.pdf")
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = (
        SimpleNamespace(uuid=str(existing.id)) if index_present else None
    )
    fake_connection = MagicMock()
    fake_connection.session.side_effect = _weaviate_session

    monkeypatch.setattr(weaviate_docs, "get_db", _pooled_get_db)
    monkeypatch.setattr(
        weaviate_docs,
        "get_connection",
        lambda *, caller_reports_failure=False: (
            fake_connection if caller_reports_failure else pytest.fail("expected caller_reports_failure=True")
        ),
    )
    monkeypatch.setattr(
        weaviate_docs,
        "get_user_collections",
        lambda _client, user_id: (MagicMock(), pdf_collection),
    )
    report_mock = MagicMock()
    monkeypatch.setattr("src.lib.document_cleanup.runtime.report_runtime_exception", report_mock)

    sessions = []
    cleanup_calls = []
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _PooledFakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: _FakeProvider(),
        find_existing_source_document_fn=lambda *_args, **_kwargs: existing,
        cleanup_document_dependencies_fn=lambda session, document_id: cleanup_calls.append(
            (session, document_id)
        ),
        import_batch_limit_provider=lambda: 10,
    )

    try:
        result = await service.resolve_identifiers(
            identifiers="123",
            user={"sub": "user-1"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="curator-token",
            ),
        )
    finally:
        pool.dispose()

    pdf_collection.query.fetch_object_by_id.assert_called_once_with(
        str(existing.id), return_properties=[],
    )
    report_mock.assert_not_called()
    if index_present:
        assert result.results[0].status == "duplicate"
        assert result.results[0].existing_document_id == str(existing.id)
        assert cleanup_calls == []
        assert all(existing not in session.deleted for session in sessions)
    else:
        assert result.results[0].status == "resolved"
        assert result.duplicate_count == 0
        assert len(cleanup_calls) == 1 and cleanup_calls[0][1] == existing.id
        assert any(existing in session.deleted for session in sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_broken", [False, True])
async def test_identifier_duplicate_index_outage_preserves_row_and_reports_once(
    tmp_path, monkeypatch, caplog, reporter_broken,
):
    import logging
    from unittest.mock import MagicMock
    from src.lib.weaviate_client import documents as weaviate_docs

    existing = SimpleNamespace(id=uuid4(), filename="private-paper-title.pdf")
    secret_detail = f"secret-weaviate-token {existing.id}"

    def _unavailable_connection(*, caller_reports_failure=False):
        assert caller_reports_failure is True
        raise ConnectionError(secret_detail)

    monkeypatch.setattr(weaviate_docs, "get_connection", _unavailable_connection)
    report_mock = MagicMock(
        side_effect=RuntimeError("sentry transport down") if reporter_broken else None
    )
    monkeypatch.setattr("src.lib.document_cleanup.runtime.report_runtime_exception", report_mock)

    sessions = []
    cleanup_calls = []
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=42)),
        provider_factory=lambda: _FakeProvider(),
        find_existing_source_document_fn=lambda *_args, **_kwargs: existing,
        cleanup_document_dependencies_fn=lambda session, document_id: cleanup_calls.append(
            (session, document_id)
        ),
        import_batch_limit_provider=lambda: 10,
    )

    with caplog.at_level(logging.WARNING):
        result = await service.resolve_identifiers(
            identifiers="123",
            user={"sub": "private-curator"},
            document_source_context=DocumentSourceRequestContext(
                bearer_kind=ProviderBearerKind.CURATOR,
                provider_groups=("FBStaff",),
                authorized_group_ids=("FB",),
                curator_token="private-curator-token",
            ),
        )

    assert result.results[0].status == "duplicate"
    assert result.results[0].existing_document_id == str(existing.id)
    assert cleanup_calls == []
    assert all(existing not in session.deleted for session in sessions)

    report_mock.assert_called_once()
    (sanitized_exc,) = report_mock.call_args.args
    assert isinstance(sanitized_exc, RuntimeError)
    assert str(sanitized_exc) == "Duplicate index existence check failed during document intake"
    assert sanitized_exc.__traceback__ is not None
    assert sanitized_exc.__cause__ is None
    assert sanitized_exc.__context__ is None
    assert report_mock.call_args.kwargs == {
        "component": "document_sources",
        "operation": "duplicate_index_lookup_failed",
        "context": {"exception_type": "ConnectionError"},
        "fingerprint": ["duplicate_index_lookup_failed", "document_sources", "ConnectionError"],
        "include_request": False,
    }
    assert secret_detail not in repr(report_mock.call_args)
    assert str(existing.id) not in repr(report_mock.call_args)
    assert "private-paper-title.pdf" not in repr(report_mock.call_args)
    assert secret_detail not in caplog.text
    assert str(existing.id) not in caplog.text
    assert caplog.records
    assert all(getattr(record, "sentry_skip_event", False) is True for record in caplog.records)


@pytest.mark.asyncio
async def test_identifier_duplicate_non_bool_existence_preserves_row_and_reports_type_error(
    monkeypatch,
):
    from unittest.mock import MagicMock

    report_mock = MagicMock()
    monkeypatch.setattr("src.lib.document_cleanup.runtime.report_runtime_exception", report_mock)

    sessions = []
    cleanup_calls = []
    service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession(sessions),
        document_exists_fn=AsyncMock(return_value=None),
        cleanup_document_dependencies_fn=lambda session, document_id: cleanup_calls.append(
            (session, document_id)
        ),
    )
    session = _FakeSession(sessions)
    existing = SimpleNamespace(id=uuid4())

    result = await service._resolve_phantom_duplicate(session, existing, user_sub="user-1")

    assert result is existing
    assert cleanup_calls == []
    assert session.deleted == []
    report_mock.assert_called_once()
    assert report_mock.call_args.kwargs["context"] == {"exception_type": "TypeError"}
    assert report_mock.call_args.kwargs["include_request"] is False


@pytest.mark.asyncio
async def test_resolve_and_import_propagate_provider_scope_warning_and_omit_when_absent(tmp_path):
    from fastapi import BackgroundTasks
    from src.lib.document_sources.models import SourceReferenceScopeWarning

    warning = SourceReferenceScopeWarning(
        code="outside_group_scope",
        label="Outside GROUP_A scope",
        message="This reference is outside GROUP_A (currently in: GROUP_B).",
        member_groups=("GROUP_B",),
    )

    class _ScopeWarningFakeProvider(_FakeProvider):
        def __init__(self, *, emitted_warning: SourceReferenceScopeWarning | None):
            source, converted = _ready_artifacts()
            source = SourceArtifact(
                provider=source.provider,
                artifact_id=source.artifact_id,
                role=source.role,
                artifact_format=source.artifact_format,
                status=source.status,
                reference_id=source.reference_id,
                reference_curie=source.reference_curie,
                display_name=source.display_name,
                md5sum=source.md5sum,
                access_policy=SourceAccessPolicy(
                    scope=SourceAccessScope.RESTRICTED,
                    group_ids=("GROUP_A",),
                ),
            )
            super().__init__(artifacts=(source, converted))
            self._emitted_warning = emitted_warning
            self.scope_warning_calls: list[tuple[str | None, tuple[str, ...]]] = []

        def reference_scope_warning(self, reference, *, authorized_group_ids):
            self.scope_warning_calls.append(
                (reference.reference_curie, tuple(authorized_group_ids))
            )
            return self._emitted_warning

    warning_provider = _ScopeWarningFakeProvider(emitted_warning=warning)
    sessions = []
    dispatch = _DispatchRecorder()
    service = IdentifierImportService(
        upload_execution_service=dispatch,
        session_factory=lambda: _FakeSession(sessions),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: warning_provider,
        create_document_fn=AsyncMock(),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-warn-1"),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    context = DocumentSourceRequestContext(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider_groups=("group-a-curators",),
        authorized_group_ids=("GROUP_A",),
        curator_token="curator-token",
    )

    resolved = await service.resolve_identifiers(
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert resolved.results[0].status == "resolved"
    assert resolved.results[0].scope_warning == warning
    assert resolved.to_dict()["results"][0]["scope_warning"] == {
        "code": "outside_group_scope",
        "label": "Outside GROUP_A scope",
        "message": "This reference is outside GROUP_A (currently in: GROUP_B).",
        "member_groups": ["GROUP_B"],
    }
    assert warning_provider.scope_warning_calls == [("AGRKB:123", ("GROUP_A",))]

    # Import remains non-blocking and still carries the warning.
    imported = await service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert imported.imported_count == 1
    assert imported.results[0].status == "imported"
    assert imported.results[0].scope_warning == warning
    assert imported.to_dict()["results"][0]["scope_warning"]["code"] == "outside_group_scope"

    # When the provider emits no warning, to_dict() omits scope_warning cleanly.
    no_warning_service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: _ScopeWarningFakeProvider(emitted_warning=None),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    resolved_clean = await no_warning_service.resolve_identifiers(
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert resolved_clean.results[0].scope_warning is None
    assert "scope_warning" not in resolved_clean.to_dict()["results"][0]


@pytest.mark.asyncio
async def test_scope_warning_survives_duplicates_and_post_decision_errors(tmp_path):
    from fastapi import BackgroundTasks
    from src.lib.document_sources.models import (
        DocumentSourceAccessDenied,
        SourceReferenceScopeWarning,
    )
    from src.models.api_schemas import DocumentSourceSupplementChoice

    warning = SourceReferenceScopeWarning(
        code="outside_group_scope",
        label="Outside GROUP_A scope",
        message="This reference is outside GROUP_A (currently in: GROUP_B).",
        member_groups=("GROUP_B",),
    )

    class _ScopeWarningFakeProvider(_FakeProvider):
        def __init__(self, *, artifacts=None, download_error: Exception | None = None):
            if artifacts is None:
                source, converted = _ready_artifacts()
                source = SourceArtifact(
                    provider=source.provider,
                    artifact_id=source.artifact_id,
                    role=source.role,
                    artifact_format=source.artifact_format,
                    status=source.status,
                    reference_id=source.reference_id,
                    reference_curie=source.reference_curie,
                    display_name=source.display_name,
                    md5sum=source.md5sum,
                    access_policy=SourceAccessPolicy(
                        scope=SourceAccessScope.RESTRICTED,
                        group_ids=("GROUP_A",),
                    ),
                )
                artifacts = (source, converted)
            super().__init__(artifacts=artifacts)
            self.download_error = download_error

        async def list_artifacts(self, reference, *, request_bearer_token=None):
            self.list_artifact_calls.append(
                {"reference": reference, "request_bearer_token": request_bearer_token}
            )
            return list(self.artifacts)

        def reference_scope_warning(self, _reference, *, authorized_group_ids):
            assert tuple(authorized_group_ids) == ("GROUP_A",)
            return warning

    context = DocumentSourceRequestContext(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider_groups=("group-a-curators",),
        authorized_group_ids=("GROUP_A",),
        curator_token="curator-token",
    )

    # 1) Source duplicate preserves scope_warning on resolve.
    existing_doc = SimpleNamespace(id=uuid4(), filename="already-imported.pdf")
    dup_service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: _ScopeWarningFakeProvider(),
        document_exists_fn=AsyncMock(return_value=True),
        find_existing_source_document_fn=lambda *_args, **_kwargs: existing_doc,
        import_batch_limit_provider=lambda: 10,
    )
    dup_resolved = await dup_service.resolve_identifiers(
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert dup_resolved.results[0].status == "duplicate"
    assert dup_resolved.results[0].scope_warning == warning

    # 2) Hash duplicate during import preserves scope_warning.
    class _HashDupSession(_FakeSession):
        def execute(self, *_args, **_kwargs):
            return _ExecuteResult(row=existing_doc)

    hash_dup_service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _HashDupSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: _ScopeWarningFakeProvider(),
        document_exists_fn=AsyncMock(return_value=True),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    hash_dup = await hash_dup_service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert hash_dup.results[0].status == "duplicate"
    assert hash_dup.results[0].scope_warning == warning

    # 3) NO_SOURCE_ARTIFACT preserves scope_warning.
    no_pdf_service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: _ScopeWarningFakeProvider(artifacts=()),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    no_pdf = await no_pdf_service.resolve_identifiers(
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert no_pdf.results[0].status == "error"
    assert no_pdf.results[0].error_code == "document_source_no_source_artifact"
    assert no_pdf.results[0].scope_warning == warning

    # 4) Supplement refusal (file_not_tickable) preserves scope_warning.
    source_only = (_ScopeWarningFakeProvider().artifacts[0],)
    refusal_service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: _ScopeWarningFakeProvider(artifacts=source_only),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    refused = await refusal_service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
        supplements=[
            DocumentSourceSupplementChoice(
                identifier="123",
                provider_file_id="supp-1",
                md5="md5-supp-1",
                converted_md5=None,
            )
        ],
    )
    assert refused.results[0].status == "error"
    assert refused.results[0].error_code == "file_not_tickable"
    assert refused.results[0].scope_warning == warning

    # 5) Post-resolution download failure preserves scope_warning.
    download_err_service = IdentifierImportService(
        upload_execution_service=_DispatchRecorder(),
        session_factory=lambda: _FakeSession([]),
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=7)),
        provider_factory=lambda: _ScopeWarningFakeProvider(
            download_error=DocumentSourceAccessDenied("denied")
        ),
        find_existing_source_document_fn=lambda *_args, **_kwargs: None,
        import_batch_limit_provider=lambda: 10,
    )
    download_err = await download_err_service.import_identifiers(
        background_tasks=BackgroundTasks(),
        identifiers="123",
        user={"sub": "user-1"},
        document_source_context=context,
    )
    assert download_err.results[0].status == "error"
    assert download_err.results[0].error_code == "document_source_access_denied"
    assert download_err.results[0].scope_warning == warning
