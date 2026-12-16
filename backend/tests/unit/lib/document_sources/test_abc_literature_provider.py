"""Tests for the ABC Literature document-source adapter."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, call

import pytest
from src.lib.document_sources.identifier_import import (
    ReferenceImportDecisionStatus,
    select_reference_import_candidate,
)
from src.lib.document_sources.import_selection import source_artifact_is_authorized
from src.lib.document_sources.main_text import select_preferred_main_text_artifact
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceConfigError,
    DocumentSourceError,
    DocumentSourceReferenceNotFound,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceConversionStatus,
    SourceReference,
)
from agr_ai_curation_alliance.document_sources.abc_literature import (
    ABCLiteratureDocumentSourceProvider,
)
from agr_ai_curation_alliance.document_sources.registration import (
    _build_abc_literature_client_config,
    get_document_source_provider_registrations,
)
from src.lib.document_sources.registry import (
    get_configured_document_source_provider,
)
from agr_ai_curation_alliance.literature.client import (
    ABCLiteratureAuthMode,
    ABCLiteratureConfigError,
    ABCLiteratureHTTPError,
)
from src.lib.document_sources.models import ProviderBearerKind


def test_abc_registration_owns_public_identifier_guidance() -> None:
    registration = get_document_source_provider_registrations()[0]

    assert registration.presentation.display_label == "ABC Literature"
    assert registration.presentation.short_label == "ABC"
    assert registration.presentation.as_public_dict()["short_label"] == "ABC"
    assert registration.presentation.identifier_help_label == (
        "PMID, PubMed ID, AGRKB, or ABC identifiers; comma or newline separated."
    )
    assert registration.presentation.identifier_examples == (
        "PMID:23970418",
        "PubMed ID 23970418",
        "AGRKB:101000000055784",
    )


class FakeABCLiteratureClient:
    def __init__(self):
        self.calls: list[tuple[str, Any]] = []
        self.external_lookup_payload: dict[str, Any] = {}
        self.cross_reference_payload: dict[str, Any] = {}
        self.show_reference_payload: dict[str, Any] = {}
        self.show_referencefiles_payload: dict[str, Any] = {}
        self.by_md5_payload: list[dict[str, Any]] = []
        self.by_md5_error: Exception | None = None
        self.conversion_payload: dict[str, Any] = {}
        self.conversion_error: Exception | None = None
        self.download_payload = b"artifact-bytes"
        self.download_error: Exception | None = None
        self.closed = False

    async def lookup_external_curie(
        self,
        external_curie: str,
        *,
        request_bearer_token: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "lookup_external_curie",
                {
                    "external_curie": external_curie,
                    "request_bearer_token": request_bearer_token,
                },
            )
        )
        return self.external_lookup_payload

    async def lookup_cross_reference(
        self,
        cross_reference: str,
        *,
        request_bearer_token: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "lookup_cross_reference",
                {
                    "cross_reference": cross_reference,
                    "request_bearer_token": request_bearer_token,
                },
            )
        )
        return self.cross_reference_payload

    async def show_reference(
        self,
        reference: str,
        *,
        request_bearer_token: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "show_reference",
                {
                    "reference": reference,
                    "request_bearer_token": request_bearer_token,
                },
            )
        )
        return self.show_reference_payload

    async def show_referencefiles(
        self,
        reference: str,
        *,
        request_bearer_token: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "show_referencefiles",
                {
                    "reference": reference,
                    "request_bearer_token": request_bearer_token,
                },
            )
        )
        return self.show_referencefiles_payload

    async def lookup_referencefile_by_md5(
        self,
        md5sum: str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(
            (
                "lookup_referencefile_by_md5",
                {
                    "md5sum": md5sum,
                    "request_bearer_token": request_bearer_token,
                },
            )
        )
        if self.by_md5_error:
            raise self.by_md5_error
        return self.by_md5_payload

    async def download_referencefile(
        self,
        artifact_id: str,
        *,
        request_bearer_token: str | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        call_kwargs: dict[str, Any] = {
            "artifact_id": artifact_id,
            "request_bearer_token": request_bearer_token,
        }
        if max_bytes is not None:
            call_kwargs["max_bytes"] = max_bytes
        self.calls.append(("download_referencefile", call_kwargs))
        if self.download_error:
            raise self.download_error
        return self.download_payload

    async def request_referencefile_conversion(
        self,
        reference: str,
        *,
        wait: bool = False,
        dry_run: bool = False,
        request_bearer_token: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "request_referencefile_conversion",
                {
                    "reference": reference,
                    "wait": wait,
                    "dry_run": dry_run,
                    "request_bearer_token": request_bearer_token,
                },
            )
        )
        if self.conversion_error:
            raise self.conversion_error
        return self.conversion_payload

    async def search_references(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("search_references", payload))
        return {"results": []}

    async def aclose(self) -> None:
        self.closed = True


def provider_from_fake(
    fake_client: FakeABCLiteratureClient,
) -> ABCLiteratureDocumentSourceProvider:
    return ABCLiteratureDocumentSourceProvider(fake_client)  # type: ignore[arg-type]


def _main_markdown(*, artifact_id: str, display_name: str) -> SourceArtifact:
    return SourceArtifact(
        provider="abc_literature",
        artifact_id=artifact_id,
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        display_name=display_name,
        metadata={"file_class": "converted_merged_main", "file_extension": "md"},
    )


def test_main_text_contract_excludes_tei_before_ranking() -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())
    tei = _main_markdown(artifact_id="tei-1", display_name="paper_tei.md")
    nxml = _main_markdown(artifact_id="nxml-1", display_name="paper_nxml.md")
    merged = _main_markdown(artifact_id="merged-1", display_name="paper_merged.md")

    assert select_preferred_main_text_artifact(provider, [tei]) == (None, 0)
    assert select_preferred_main_text_artifact(provider, [tei, merged, nxml]) == (
        nxml,
        1,
    )
    assert provider.main_text_artifact_sort_key(nxml) == (0,)
    assert provider.main_text_artifact_sort_key(merged) == (1,)


def test_checksum_match_uses_local_pdf_only_for_supplements() -> None:
    provider = ABCLiteratureDocumentSourceProvider(client=None)  # type: ignore[arg-type]

    def _source(file_class: str) -> SourceArtifact:
        return SourceArtifact(
            provider="abc_literature",
            artifact_id=f"{file_class}-1",
            role=SourceArtifactRole.SOURCE_PDF,
            artifact_format=SourceArtifactFormat.PDF,
            status=SourceArtifactStatus.AVAILABLE,
            access_policy=SourceAccessPolicy(scope=SourceAccessScope.GLOBAL),
            metadata={"file_class": file_class},
        )

    assert provider.checksum_match_uses_local_pdf(_source("supplement")) is True
    assert provider.checksum_match_uses_local_pdf(_source("main")) is False


def test_reference_source_artifact_sort_key_prefers_curator_mod_over_global() -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())
    mod_pdf = SourceArtifact(
        provider="abc_literature",
        artifact_id="mod-pdf",
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        access_policy=SourceAccessPolicy(
            scope=SourceAccessScope.RESTRICTED,
            group_ids=("FB",),
        ),
        metadata={
            "file_class": "main",
            "file_publication_status": "final",
            "pdf_type": "pdf",
            "mod_abbreviations": ("FB",),
        },
    )
    shared_pdf = SourceArtifact(
        provider="abc_literature",
        artifact_id="shared-pdf",
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.GLOBAL),
        metadata={
            "file_class": "main",
            "file_publication_status": "final",
            "pdf_type": "pdf",
        },
    )

    assert provider.reference_source_artifact_sort_key(
        mod_pdf,
        ("fb",),
    ) < provider.reference_source_artifact_sort_key(
        shared_pdf,
        ("fb",),
    )


@pytest.mark.asyncio
async def test_reference_import_uses_actual_abc_main_pdf_precedence() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41902664",
        reference_curie="AGRKB:101",
        title="Production-shaped ABC paper",
    )
    fake_client.show_reference_payload = {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "Production-shaped ABC paper",
    }
    fake_client.show_referencefiles_payload = {
        "referencefiles": [
            {
                "referencefile_id": 9001,
                "reference_id": 101,
                "file_class": "supplement",
                "file_extension": "pdf",
                "file_publication_status": "final",
                "pdf_type": "pdf",
                "referencefile_mods": [{"mod_abbreviation": "FB"}],
            },
            {
                "referencefile_id": 9002,
                "reference_id": 101,
                "file_class": "main",
                "file_extension": "pdf",
                "file_publication_status": "obsolete",
                "pdf_type": "pdf",
                "referencefile_mods": [{"mod_abbreviation": "FB"}],
            },
            {
                "referencefile_id": 5015962,
                "reference_id": 101,
                "display_name": "PMC13232752.1",
                "file_class": "main",
                "file_extension": "pdf",
                "file_publication_status": "final",
                "pdf_type": "pdf",
                "referencefile_mods": [{"mod_abbreviation": None}],
            },
            {
                "referencefile_id": 5013742,
                "reference_id": 101,
                "display_name": "41902664",
                "file_class": "main",
                "file_extension": "pdf",
                "file_publication_status": "final",
                "pdf_type": "pdf",
                "referencefile_mods": [{"mod_abbreviation": "FB"}],
            },
            {
                "referencefile_id": 5020781,
                "reference_id": 101,
                "display_name": "PMC13232752.1_nxml",
                "file_class": "converted_merged_main",
                "file_extension": "md",
                "file_publication_status": "final",
                "referencefile_mods": [{"mod_abbreviation": None}],
            },
        ]
    }
    provider = provider_from_fake(fake_client)

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:41902664",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5013742"
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "5020781"

def test_package_builds_complete_abc_client_config_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("ABC_LITERATURE_API_BASE_URL", " https://literature.example/api ")
    monkeypatch.setenv("ABC_LITERATURE_AUTH_MODE", "cognito_client_credentials")
    monkeypatch.setenv("ABC_LITERATURE_BEARER_TOKEN", "static-token")
    monkeypatch.setenv("ABC_LITERATURE_COGNITO_TOKEN_URL", "https://auth.example/token")
    monkeypatch.setenv("ABC_LITERATURE_COGNITO_CLIENT_ID", "client-id")
    monkeypatch.setenv("ABC_LITERATURE_COGNITO_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("ABC_LITERATURE_COGNITO_SCOPE", "scope/read")
    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", "12.5")

    config = _build_abc_literature_client_config()

    assert config.base_url == "https://literature.example/api"
    assert config.auth_mode is ABCLiteratureAuthMode.COGNITO_CLIENT_CREDENTIALS
    assert config.bearer_token == "static-token"
    assert config.cognito_token_url == "https://auth.example/token"
    assert config.cognito_client_id == "client-id"
    assert config.cognito_client_secret == "client-secret"
    assert config.cognito_scope == "scope/read"
    assert config.timeout_seconds == 12.5


def test_package_rejects_unknown_abc_auth_mode(monkeypatch) -> None:
    monkeypatch.setenv("ABC_LITERATURE_API_BASE_URL", "https://literature.example/api")
    monkeypatch.setenv("ABC_LITERATURE_AUTH_MODE", "unknown")

    with pytest.raises(ABCLiteratureConfigError, match="ABC_LITERATURE_AUTH_MODE"):
        _build_abc_literature_client_config()


@pytest.mark.parametrize(
    ("raw_timeout", "expected_timeout"),
    [
        (None, 10.0),
        ("not-a-number", 10.0),
        ("0", 0.1),
    ],
)
def test_package_preserves_document_source_timeout_defaults_and_minimum(
    monkeypatch,
    raw_timeout: str | None,
    expected_timeout: float,
) -> None:
    monkeypatch.setenv("ABC_LITERATURE_API_BASE_URL", "https://literature.example/api")
    if raw_timeout is None:
        monkeypatch.delenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", raw_timeout)

    assert _build_abc_literature_client_config().timeout_seconds == expected_timeout


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["ZDB-PUB-200229-13", "ZFIN:ZDB-PUB-200229-13"])
async def test_zfin_publication_identifier_uses_canonical_cross_reference(identifier) -> None:
    client = FakeABCLiteratureClient()
    client.cross_reference_payload = {"id": 202, "curie": "AGRKB:202"}
    provider = provider_from_fake(client)
    normalized = provider.normalize_identifier(identifier)
    assert normalized.normalized == "ZFIN:ZDB-PUB-200229-13"
    assert provider.normalize_identifier(normalized.normalized).normalized == normalized.normalized
    await provider.resolve_reference(identifier, request_bearer_token="curator-token")
    assert client.calls == [("lookup_cross_reference", {
        "cross_reference": "ZFIN:ZDB-PUB-200229-13",
        "request_bearer_token": "curator-token",
    })]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,endpoint", [(404, "/reference/by_cross_reference/test"), (404, "token"), (401, "/reference/test"), (403, "/reference/test"), (429, "/reference/test"), (500, "/reference/test")])
async def test_reference_lookup_classifies_only_not_found(status, endpoint) -> None:
    from src.lib.document_sources.models import DocumentSourceLoginExpired

    class FailingClient(FakeABCLiteratureClient):
        async def lookup_cross_reference(self, *args, **kwargs):
            raise ABCLiteratureHTTPError("lookup failed", status_code=status, endpoint=endpoint)

    provider = provider_from_fake(FailingClient())
    with pytest.raises(DocumentSourceError) as error:
        await provider.resolve_reference("ZDB-PUB-200229-13")
    assert isinstance(error.value, DocumentSourceReferenceNotFound) is (status == 404 and endpoint != "token")
    assert isinstance(error.value, DocumentSourceLoginExpired) is (status == 401)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "method"),
    [
        ("AGRKB:101", "show_reference"),
        ("PMID:12345", "lookup_external_curie"),
        ("PMID:12345", "show_reference"),
        ("ZDB-PUB-200229-13", "lookup_cross_reference"),
    ],
)
async def test_resolve_reference_maps_401_to_login_expired(identifier: str, method: str) -> None:
    from src.lib.document_sources.models import DocumentSourceLoginExpired

    class RefusedClient(FakeABCLiteratureClient):
        async def show_reference(self, *args, **kwargs):
            if method == "show_reference":
                raise ABCLiteratureHTTPError("unauthorized", status_code=401, endpoint="/reference/AGRKB:101")
            return await super().show_reference(*args, **kwargs)

        async def lookup_external_curie(self, *args, **kwargs):
            if method == "lookup_external_curie":
                raise ABCLiteratureHTTPError("unauthorized", status_code=401, endpoint="/reference/by_external_curie")
            return _abc_external_lookup("PMID:12345", reference_curie="AGRKB:101")

        async def lookup_cross_reference(self, *args, **kwargs):
            if method == "lookup_cross_reference":
                raise ABCLiteratureHTTPError("unauthorized", status_code=401, endpoint="/reference/by_cross_reference")
            return await super().lookup_cross_reference(*args, **kwargs)

    provider = provider_from_fake(RefusedClient())
    with pytest.raises(DocumentSourceLoginExpired):
        await provider.resolve_reference(identifier, request_bearer_token="expired-token")


@pytest.mark.parametrize("identifier", ["FBrf0123456", "FB:FBrf0123456", "ZDB-GENE-200229-13", "ZDB-PUB-20-13", "ZFIN:ZDB-PUB-200229-13"])
def test_zfin_normalization_does_not_rewrite_other_cross_references(identifier) -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())
    assert provider.normalize_identifier(identifier).normalized == identifier


@pytest.mark.parametrize(
    ("raw_identifier", "expected_normalized"),
    [
        ("123", "PMID:123"),
        ("  123  ", "PMID:123"),
        ("PMID:123", "PMID:123"),
        ("pmid: 123", "PMID:123"),
        ("PubMed ID 123", "PMID:123"),
        ("PubMed ID: 123", "PMID:123"),
        ("PubMed ID#123", "PMID:123"),
        ("agrkb:101", "AGRKB:101"),
        ("abc:ABC-1", "ABC:ABC-1"),
        ("FBrf0223182", "FBrf0223182"),
    ],
)
def test_abc_provider_normalizes_supported_identifier_forms(
    raw_identifier: str,
    expected_normalized: str,
) -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())
    result = provider.normalize_identifier(raw_identifier)
    assert result.is_valid is True
    assert result.normalized == expected_normalized


@pytest.mark.parametrize(
    ("raw_identifier", "expected_error"),
    [
        ("", "Identifier is empty"),
        ("   ", "Identifier is empty"),
        ("doi:10.123/example", "Unsupported identifier"),
        ("https://example.org/123", "Unsupported identifier"),
        ("not an identifier", "Unsupported identifier"),
    ],
)
def test_abc_provider_rejects_empty_and_unsupported_identifiers(
    raw_identifier: str,
    expected_error: str,
) -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())
    result = provider.normalize_identifier(raw_identifier)
    assert result.is_valid is False
    assert result.normalized is None
    assert result.error is not None
    assert expected_error in result.error


def _abc_external_lookup(
    external_curie: str,
    *,
    reference_curie: str | None,
    title: str = "",
    external_curie_found: bool = True,
) -> dict[str, Any]:
    """ABC ``ReferenceExternalLookupResponse`` for ``/reference/external_lookup``."""

    return {
        "exists_in_db": reference_curie is not None,
        "reference_curie": reference_curie,
        "external_curie": external_curie,
        "external_curie_found": external_curie_found,
        "title": title,
    }


@pytest.mark.asyncio
async def test_resolve_numeric_identifier_as_pmid() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:12345",
        reference_curie="AGRKB:101",
        title="Example paper",
    )
    fake_client.show_reference_payload = {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "Example paper",
        "cross_references": [
            _abc_cross_reference(1, "PMID:12345", "PMID"),
            _abc_cross_reference(2, "DOI:10.1234/example", "DOI"),
        ],
    }
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("12345")

    assert fake_client.calls == [
        (
            "lookup_external_curie",
            {"external_curie": "PMID:12345", "request_bearer_token": None},
        ),
        (
            "show_reference",
            {"reference": "AGRKB:101", "request_bearer_token": None},
        ),
    ]
    assert reference.provider == "abc_literature"
    assert reference.reference_id == "101"
    assert reference.reference_curie == "AGRKB:101"
    assert reference.title == "Example paper"
    assert reference.external_ids == {
        "pmid": "12345",
        "doi": "10.1234/example",
        "cross_references": ["PMID:12345", "DOI:10.1234/example"],
    }


@pytest.mark.asyncio
async def test_pmid_not_in_abc_does_not_fetch_a_reference() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:99999",
        reference_curie=None,
        title="Known to PubMed only",
    )
    provider = provider_from_fake(fake_client)

    with pytest.raises(
        DocumentSourceReferenceNotFound,
        match="No matching reference was found in ABC Literature",
    ):
        await provider.resolve_reference("PMID:99999")

    assert fake_client.calls == [
        (
            "lookup_external_curie",
            {"external_curie": "PMID:99999", "request_bearer_token": None},
        )
    ]


@pytest.mark.asyncio
async def test_select_reference_import_candidate_returns_reference_not_found_for_missing_pmid() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:99999",
        reference_curie=None,
        title="Known to PubMed only",
    )
    provider = provider_from_fake(fake_client)

    decision = await select_reference_import_candidate(
        provider=provider,
        identifier="PMID:99999",
        authorized_group_ids=("FB",),
        bearer_kind=ProviderBearerKind.CURATOR,
        request_bearer_token="curator-token",
    )

    assert decision.status == ReferenceImportDecisionStatus.REFERENCE_NOT_FOUND
    assert decision.provider == "abc_literature"
    assert decision.identifier == "PMID:99999"
    assert decision.reference is None
    assert decision.selected is None
    assert "No matching reference was found in ABC Literature" in (decision.message or "")
    assert fake_client.calls == [
        (
            "lookup_external_curie",
            {"external_curie": "PMID:99999", "request_bearer_token": "curator-token"},
        )
    ]


@pytest.mark.asyncio
async def test_file_listing_endpoint_returns_404_reference_not_found_for_missing_pmid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import HTTPException
    from starlette.requests import Request

    from src.api import documents
    from src.lib.document_sources.access import DocumentSourceRequestContext

    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:99999",
        reference_curie=None,
        title="Known to PubMed only",
    )
    provider = provider_from_fake(fake_client)

    monkeypatch.setattr(documents, "external_document_source_import_enabled", lambda: True)

    async def context(**_):
        return DocumentSourceRequestContext(
            provider_groups=("FB",),
            authorized_group_ids=("FB",),
            bearer_kind=ProviderBearerKind.CURATOR,
            curator_token="curator-token",
        )

    async def provision(_principal):
        return SimpleNamespace(id=7)

    reporter = Mock()
    monkeypatch.setattr(documents, "_document_source_context_or_503", context)
    monkeypatch.setattr(documents, "provision_user_async", provision)
    monkeypatch.setattr(documents, "principal_from_claims", lambda claims: claims)
    monkeypatch.setattr(documents, "report_runtime_exception", reporter)
    monkeypatch.setattr(
        "src.lib.document_sources.registry.get_configured_document_source_provider",
        lambda: provider,
    )

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/weaviate/document-sources/files",
            "query_string": b"identifier=PMID:99999",
            "headers": [],
        }
    )

    with pytest.raises(HTTPException) as raised:
        await documents.list_document_source_files_by_identifier(
            request,
            identifier="PMID:99999",
            user={"sub": "curator"},
        )

    assert raised.value.status_code == 404
    assert raised.value.detail == {"error": "reference_not_found"}
    reporter.assert_not_called()
    assert fake_client.calls == [
        (
            "lookup_external_curie",
            {"external_curie": "PMID:99999", "request_bearer_token": "curator-token"},
        )
    ]
    assert fake_client.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 403, 500])
async def test_pmid_reference_fetch_failure_uses_lookup_error_mapping(status) -> None:
    class FailingShowClient(FakeABCLiteratureClient):
        async def show_reference(self, *args, **kwargs):
            raise ABCLiteratureHTTPError(
                "show failed",
                status_code=status,
                endpoint="/reference/AGRKB:101",
            )

    fake_client = FailingShowClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:12345",
        reference_curie="AGRKB:101",
    )
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceError) as error:
        await provider.resolve_reference("PMID:12345")

    assert isinstance(error.value, DocumentSourceReferenceNotFound) is (status == 404)


@pytest.mark.asyncio
async def test_resolve_doi_as_cross_reference() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.cross_reference_payload = {
        "reference_id": 202,
        "curie": "AGRKB:202",
        "cross_references": [
            {
                "cross_reference_id": 7,
                "curie": "DOI:10.1234/example",
                "curie_prefix": "DOI",
                "is_obsolete": False,
            }
        ],
    }
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("10.1234/example")

    assert fake_client.calls == [
        (
            "lookup_cross_reference",
            {
                "cross_reference": "10.1234/example",
                "request_bearer_token": None,
            },
        )
    ]
    assert reference.reference_id == "202"
    assert reference.reference_curie == "AGRKB:202"
    assert reference.external_ids == {
        "doi": "10.1234/example",
        "cross_references": ["DOI:10.1234/example"],
    }


def _abc_cross_reference(
    cross_reference_id: int,
    curie: str,
    curie_prefix: str,
    *,
    is_obsolete: bool | None = False,
) -> dict[str, Any]:
    """One entry of ABC's ``ReferenceSchemaShow.cross_references``."""

    return {
        "cross_reference_id": cross_reference_id,
        "curie": curie,
        "curie_prefix": curie_prefix,
        "url": f"https://example.org/{cross_reference_id}",
        "pages": [{"name": "reference", "url": None}],
        "is_obsolete": is_obsolete,
        "issn_type": None,
    }


@pytest.mark.asyncio
async def test_show_reference_reads_identifiers_from_abc_cross_references() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = {
        "reference_id": 303,
        "curie": "AGRKB:303",
        "title": "ABC-shaped paper",
        "cross_references": [
            _abc_cross_reference(1, "PMID:41902664", "PMID"),
            _abc_cross_reference(2, "DOI:10.1016/j.cell.2020.01.001", "DOI"),
            _abc_cross_reference(3, "PMCID:PMC7000001", "PMCID"),
            _abc_cross_reference(4, "FB:FBrf0250001", "FB", is_obsolete=None),
            _abc_cross_reference(5, "PMID:11111111", "PMID", is_obsolete=True),
        ],
    }
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("AGRKB:303")

    assert reference.external_ids == {
        "pmid": "41902664",
        "doi": "10.1016/j.cell.2020.01.001",
        "pmcid": "PMC7000001",
        "cross_references": [
            "PMID:41902664",
            "DOI:10.1016/j.cell.2020.01.001",
            "PMCID:PMC7000001",
            "FB:FBrf0250001",
        ],
    }


@pytest.mark.asyncio
async def test_cross_reference_without_curie_prefix_lists_curie_only() -> None:
    fake_client = FakeABCLiteratureClient()
    entry = _abc_cross_reference(1, "PMID:12345", "PMID")
    del entry["curie_prefix"]
    fake_client.show_reference_payload = {
        "reference_id": 404,
        "curie": "AGRKB:404",
        "cross_references": [entry],
    }
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("AGRKB:404")

    assert reference.external_ids == {"cross_references": ["PMID:12345"]}


@pytest.mark.asyncio
async def test_duplicate_current_prefix_keeps_curies_but_derives_no_identifier() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = {
        "reference_id": 505,
        "curie": "AGRKB:505",
        "cross_references": [
            _abc_cross_reference(1, "DOI:10.1/first", "DOI"),
            _abc_cross_reference(2, "DOI:10.1/second", "DOI"),
            _abc_cross_reference(3, "PMID:555", "PMID"),
        ],
    }
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("AGRKB:505")

    assert reference.external_ids == {
        "pmid": "555",
        "cross_references": ["DOI:10.1/first", "DOI:10.1/second", "PMID:555"],
    }


@pytest.mark.asyncio
async def test_reference_top_level_identifier_fields_are_not_read() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = {
        "reference_id": 606,
        "curie": "AGRKB:606",
        "pmid": "999",
        "doi": "10.9/top-level",
    }
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("AGRKB:606")

    assert reference.external_ids == {}


@pytest.mark.asyncio
async def test_resolve_reference_forwards_request_bearer_token() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:12345",
        reference_curie="AGRKB:101",
        title="Example paper",
    )
    fake_client.show_reference_payload = {"reference_id": 101, "curie": "AGRKB:101"}
    provider = provider_from_fake(fake_client)

    await provider.resolve_reference(
        "PMID:12345",
        request_bearer_token="curator-token",
    )

    assert fake_client.calls == [
        (
            "lookup_external_curie",
            {
                "external_curie": "PMID:12345",
                "request_bearer_token": "curator-token",
            },
        ),
        (
            "show_reference",
            {
                "reference": "AGRKB:101",
                "request_bearer_token": "curator-token",
            },
        ),
    ]


@pytest.mark.asyncio
async def test_list_artifacts_maps_converted_markdown_access() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = {
        "referencefiles": [
            {
                "referencefile_id": 55,
                "reference_curie": "AGRKB:101",
                "display_name": "converted.md",
                "file_class": "converted_merged_main",
                "file_extension": "md",
                "referencefile_mods": [{"mod_abbreviation": None}],
            }
        ]
    }
    provider = provider_from_fake(fake_client)

    artifacts = await provider.list_artifacts("AGRKB:101")

    assert fake_client.calls == [
        (
            "show_referencefiles",
            {"reference": "AGRKB:101", "request_bearer_token": None},
        )
    ]
    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact.artifact_id == "55"
    assert artifact.role is SourceArtifactRole.CONVERTED_TEXT
    assert artifact.artifact_format is SourceArtifactFormat.MARKDOWN
    assert artifact.status is SourceArtifactStatus.AVAILABLE
    assert artifact.access_policy.scope is SourceAccessScope.UNKNOWN


@pytest.mark.asyncio
async def test_list_artifacts_maps_figure_metadata_sidecars_as_provider_metadata() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = {
        "referencefiles": [
            {
                "referencefile_id": 110,
                "reference_id": 101,
                "reference_curie": "AGRKB:101",
                "display_name": "paper_image_001",
                "file_class": "converted_main_figure_metadata",
                "file_extension": "json",
                "file_publication_status": "final",
            }
        ]
    }
    provider = provider_from_fake(fake_client)

    artifacts = await provider.list_artifacts("AGRKB:101")

    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact.artifact_id == "110"
    assert artifact.role is SourceArtifactRole.PROVIDER_METADATA
    assert artifact.artifact_format is SourceArtifactFormat.JSON
    assert artifact.status is SourceArtifactStatus.AVAILABLE
    assert artifact.metadata["file_class"] == "converted_main_figure_metadata"


@pytest.mark.asyncio
async def test_list_artifacts_forwards_request_bearer_token() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = {"referencefiles": []}
    provider = provider_from_fake(fake_client)

    await provider.list_artifacts("AGRKB:101", request_bearer_token="curator-token")

    assert fake_client.calls == [
        (
            "show_referencefiles",
            {
                "reference": "AGRKB:101",
                "request_bearer_token": "curator-token",
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("license_name, open_access", [(None, None), ("Closed license", False)])
async def test_checksum_lookup_maps_source_and_inherited_converted_access(
    license_name: str | None, open_access: bool | None
) -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_name=license_name, copyright_license_open_access=open_access
    )
    fake_client.by_md5_payload = [
        {
            "referencefile_id": 10,
            "reference_id": 101,
            "reference_curie": "AGRKB:101",
            "display_name": "source.pdf",
            "file_class": "main",
            "file_extension": "pdf",
            "md5sum": "abc123",
            "referencefile_mods": [{"mod_abbreviation": "FB"}],
            "converted_referencefiles": [
                {
                    "referencefile_id": 11,
                    "display_name": "converted.md",
                    "file_class": "converted_merged_main",
                    "file_extension": "md",
                    "referencefile_mods": [{"mod_abbreviation": None}],
                }
            ],
        }
    ]
    provider = provider_from_fake(fake_client)

    artifacts = await provider.find_artifacts_by_checksum("abc123")

    assert fake_client.calls == [
        (
            "lookup_referencefile_by_md5",
            {"md5sum": "abc123", "request_bearer_token": None},
        ),
        ("show_reference", {"reference": "AGRKB:101", "request_bearer_token": None}),
    ]
    assert [artifact.artifact_id for artifact in artifacts] == ["10", "11"]
    source_artifact, converted_artifact = artifacts
    assert source_artifact.role is SourceArtifactRole.SOURCE_PDF
    assert source_artifact.artifact_format is SourceArtifactFormat.PDF
    assert source_artifact.access_policy.scope is SourceAccessScope.RESTRICTED
    assert source_artifact.access_policy.group_ids == ("FB",)
    assert converted_artifact.parent_artifact_id == "10"
    assert converted_artifact.role is SourceArtifactRole.CONVERTED_TEXT
    assert converted_artifact.artifact_format is SourceArtifactFormat.MARKDOWN
    assert converted_artifact.status is SourceArtifactStatus.AVAILABLE
    assert converted_artifact.access_policy.scope is SourceAccessScope.RESTRICTED
    assert converted_artifact.access_policy.group_ids == ("FB",)


@pytest.mark.asyncio
@pytest.mark.parametrize("open_access", [False, True], ids=["restricted", "open_access"])
async def test_checksum_without_reference_curie_fails_closed(open_access: bool) -> None:
    fake_client = FakeABCLiteratureClient()
    row = _abc_by_md5_main_pdf("WB", open_access=open_access)
    del row["reference_curie"]
    fake_client.by_md5_payload = [row]

    with pytest.raises(DocumentSourceError, match="missing reference_curie"):
        await provider_from_fake(fake_client).find_artifacts_by_checksum("abc123")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_fields", "message"),
    [
        ({"reference_id": 101, "curie": "AGRKB:101"}, "lacks license metadata"),
        ({"reference_id": 102, "curie": "AGRKB:101"}, "reference mismatch"),
    ],
)
async def test_incomplete_or_mismatched_checksum_reference_fails_closed(reference_fields, message) -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf("WB")]
    fake_client.show_reference_payload = reference_fields

    with pytest.raises(DocumentSourceError, match=message):
        await provider_from_fake(fake_client).find_artifacts_by_checksum("abc123")


@pytest.mark.asyncio
async def test_checksum_matches_use_each_references_own_license(monkeypatch) -> None:
    fake_client = FakeABCLiteratureClient()
    first = _abc_by_md5_main_pdf("WB") | {"converted_referencefiles": []}
    second = first | {"referencefile_id": 20, "reference_id": 102, "reference_curie": "AGRKB:102"}
    fake_client.by_md5_payload = [first, second, first | {"referencefile_id": 30}]
    lookup = AsyncMock(side_effect=[
        _abc_reference_record(copyright_license_name="Named license"),
        _abc_reference_record() | {"reference_id": 102, "curie": "AGRKB:102"},
    ])
    monkeypatch.setattr(fake_client, "show_reference", lookup)

    artifacts = await provider_from_fake(fake_client).find_artifacts_by_checksum(
        "abc123", request_bearer_token="curator-token"
    )

    assert [artifact.access_policy.scope for artifact in artifacts] == [
        SourceAccessScope.UNKNOWN, SourceAccessScope.RESTRICTED, SourceAccessScope.UNKNOWN
    ]
    assert lookup.await_args_list == [
        call("AGRKB:101", request_bearer_token="curator-token"),
        call("AGRKB:102", request_bearer_token="curator-token"),
    ]


@pytest.mark.asyncio
async def test_checksum_lookup_preserves_explicit_unknown_converted_status() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.by_md5_payload = [
        {
            "referencefile_id": 10,
            "reference_id": 101,
            "reference_curie": "AGRKB:101",
            "display_name": "source.pdf",
            "file_class": "main",
            "file_extension": "pdf",
            "md5sum": "abc123",
            "referencefile_mods": [{"mod_abbreviation": "FB"}],
            "converted_referencefiles": [
                {
                    "referencefile_id": 11,
                    "display_name": "converted.md",
                    "file_class": "converted_merged_main",
                    "file_extension": "md",
                    "status": "queued",
                }
            ],
        }
    ]
    provider = provider_from_fake(fake_client)

    artifacts = await provider.find_artifacts_by_checksum("abc123")

    assert artifacts[1].role is SourceArtifactRole.CONVERTED_TEXT
    assert artifacts[1].artifact_format is SourceArtifactFormat.MARKDOWN
    assert artifacts[1].status is SourceArtifactStatus.UNKNOWN


@pytest.mark.asyncio
async def test_checksum_lookup_wraps_abc_client_errors() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.by_md5_error = ABCLiteratureHTTPError(
        "ABC Literature returned HTTP 503",
        status_code=503,
        endpoint="/reference/referencefile/by_md5/abc123",
    )
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceError, match="checksum lookup failed"):
        await provider.find_artifacts_by_checksum("abc123")


@pytest.mark.asyncio
async def test_checksum_lookup_passes_request_bearer_token() -> None:
    fake_client = FakeABCLiteratureClient()
    provider = provider_from_fake(fake_client)

    await provider.find_artifacts_by_checksum(
        "abc123",
        request_bearer_token="curator-token",
    )

    assert fake_client.calls == [
        (
            "lookup_referencefile_by_md5",
            {"md5sum": "abc123", "request_bearer_token": "curator-token"},
        )
    ]


@pytest.mark.asyncio
async def test_download_artifact_delegates_to_abc_client() -> None:
    fake_client = FakeABCLiteratureClient()
    provider = provider_from_fake(fake_client)

    payload = await provider.download_artifact("55")

    assert payload == b"artifact-bytes"
    assert fake_client.calls == [
        (
            "download_referencefile",
            {"artifact_id": "55", "request_bearer_token": None},
        )
    ]


@pytest.mark.asyncio
async def test_download_artifact_passes_request_bearer_token() -> None:
    fake_client = FakeABCLiteratureClient()
    provider = provider_from_fake(fake_client)

    payload = await provider.download_artifact(
        "55",
        request_bearer_token="curator-token",
    )

    assert payload == b"artifact-bytes"
    assert fake_client.calls == [
        (
            "download_referencefile",
            {"artifact_id": "55", "request_bearer_token": "curator-token"},
        )
    ]


@pytest.mark.asyncio
async def test_download_artifact_maps_forbidden_response_to_access_denied() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.download_error = ABCLiteratureHTTPError(
        "ABC Literature request failed",
        status_code=403,
        endpoint="/reference/referencefile/download/55",
    )
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceAccessDenied):
        await provider.download_artifact(
            "55",
            request_bearer_token="curator-token",
        )


@pytest.mark.asyncio
async def test_download_artifact_keeps_non_forbidden_http_error_generic() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.download_error = ABCLiteratureHTTPError(
        "ABC Literature request failed",
        status_code=500,
        endpoint="/reference/referencefile/download/55",
    )
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceError) as exc_info:
        await provider.download_artifact(
            "55",
            request_bearer_token="curator-token",
        )

    assert not isinstance(exc_info.value, DocumentSourceAccessDenied)


@pytest.mark.asyncio
async def test_request_conversion_delegates_with_safe_defaults() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {
        "reference_curie": "AGRKB:101",
        "status": "running",
        "job_id": "job-1",
        "converted_classes": ["converted_merged_main"],
        "per_file_progress": [
            {
                "converted": {
                    "file_class": "converted_merged_main",
                    "referencefile_id": 88,
                }
            }
        ],
    }
    provider = provider_from_fake(fake_client)

    result = await provider.request_conversion(
        "AGRKB:101",
        request_bearer_token="curator-token",
    )

    assert fake_client.calls == [
        (
            "request_referencefile_conversion",
            {
                "reference": "AGRKB:101",
                "wait": False,
                "dry_run": False,
                "request_bearer_token": "curator-token",
            },
        )
    ]
    assert result.provider == "abc_literature"
    assert result.reference_curie == "AGRKB:101"
    assert result.status is SourceConversionStatus.RUNNING
    assert result.job_id == "job-1"
    assert result.converted_classes == ("converted_merged_main",)
    assert result.per_file_progress[0]["converted"]["referencefile_id"] == 88


@pytest.mark.asyncio
async def test_conversion_maps_private_per_mod_status_to_generic_readiness() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {
        "status": "running",
        "per_mod_status": [{"mod": "FB", "main_converted": True}],
    }
    provider = provider_from_fake(fake_client)
    result = await provider.request_conversion("AGRKB:101")

    assert result.converted_classes == ("converted_merged_main",)
    assert not hasattr(result, "per_mod_status")
    # Internal re-list signal stays true, while curator-visible progress depends
    # only on aggregate status until an authorized artifact is selected (ALL-1343).
    assert provider.conversion_exposes_main_text(result) is True
    assert provider.conversion_progress_percentage(result) == 20
    assert provider.conversion_progress_message(result) == "ABC Literature conversion running"


@pytest.mark.asyncio
async def test_tei_derived_progress_row_is_not_reported_as_main_text() -> None:
    """ABC keeps listing the legacy TEI row while overwrite_tei_md re-converts the PDF."""
    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {
        "status": "running",
        "converted_classes": [],
        "per_file_progress": [
            {
                "source": {"file_class": "tei", "display_name": "00064359_Miwa22"},
                "converted": {
                    "display_name": "00064359_Miwa22_tei",
                    "file_class": "converted_merged_main",
                    "referencefile_id": 4880764,
                },
                "status": "success",
            },
            {
                "source": {"file_class": "main", "display_name": "00064359_Miwa22"},
                "status": "pending",
            },
        ],
    }
    provider = provider_from_fake(fake_client)
    result = await provider.request_conversion("AGRKB:101000000904359")

    assert provider.conversion_exposes_main_text(result) is False
    assert provider.conversion_progress_percentage(result) == 20
    # No file count (KANBAN-2191 / ALL-1725): the wait does not refresh this answer.
    assert provider.conversion_progress_message(result) == "ABC Literature conversion running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_id", "expected_message"),
    [
        ("abc-job-42", "ABC Literature conversion failed (job abc-job-42)"),
        (None, "ABC Literature conversion failed"),
        ("   ", "ABC Literature conversion failed"),
    ],
)
async def test_conversion_failure_message_omits_other_files_names_and_errors(
    job_id: str | None,
    expected_message: str,
) -> None:
    """ALL-1343: failed conversion messages keep only aggregate status and optional job ID."""
    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {
        "reference_curie": "AGRKB:101",
        "status": "failed",
        "job_id": job_id,
        "error_message": "WB_restricted_supplement.docx: private parser error",
        "converted_classes": ["converted_merged_supplement"],
        "per_file_progress": [
            {
                "source": {
                    "display_name": "WB_restricted_main.pdf",
                    "file_class": "main",
                    "referencefile_id": 77,
                },
                "status": "failed",
                "error": "WB internal PDFX stack trace",
            },
        ],
    }
    provider = provider_from_fake(fake_client)
    result = await provider.request_conversion("AGRKB:101")

    failure_message = provider.conversion_failure_message(result)
    progress_message = provider.conversion_progress_message(result)

    assert failure_message == expected_message
    assert progress_message == expected_message
    for leaked in (
        "WB_restricted_supplement.docx",
        "private parser error",
        "WB_restricted_main.pdf",
        "WB internal PDFX stack trace",
    ):
        assert leaked not in failure_message
        assert leaked not in progress_message


@pytest.mark.asyncio
async def test_request_conversion_can_wait() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {"status": "converted"}
    provider = provider_from_fake(fake_client)

    await provider.request_conversion(
        SourceReference(provider="abc_literature", reference_curie="AGRKB:101"),
        wait=True,
    )

    assert fake_client.calls == [
        (
            "request_referencefile_conversion",
            {
                "reference": "AGRKB:101",
                "wait": True,
                "dry_run": False,
                "request_bearer_token": None,
            },
        )
    ]


@pytest.mark.asyncio
async def test_request_conversion_wraps_abc_client_errors() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_error = ABCLiteratureHTTPError(
        "ABC Literature returned HTTP 503",
        status_code=503,
        endpoint="/reference/referencefile/conversion_request/AGRKB%3A101",
    )
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceError, match="conversion request failed"):
        await provider.request_conversion("AGRKB:101")


def test_registry_rejects_local_pdf_as_external_provider() -> None:
    with pytest.raises(DocumentSourceConfigError, match="local_pdf is handled"):
        get_configured_document_source_provider("local_pdf")


@pytest.mark.parametrize(
    "lookup",
    [
        get_configured_document_source_provider,
    ],
)
def test_registry_rejects_unknown_provider(lookup) -> None:
    with pytest.raises(DocumentSourceConfigError, match="unsupported_provider"):
        lookup("unsupported_provider")


def test_registry_normalizes_abc_config_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABC_LITERATURE_API_BASE_URL", raising=False)

    with pytest.raises(DocumentSourceConfigError, match="ABC_LITERATURE_API_BASE_URL"):
        get_configured_document_source_provider("abc_literature")


@pytest.mark.asyncio
async def test_provider_context_closes_underlying_client() -> None:
    fake_client = FakeABCLiteratureClient()

    async with provider_from_fake(fake_client):
        assert fake_client.closed is False

    assert fake_client.closed is True


@pytest.mark.asyncio
async def test_malformed_referencefile_payload_raises_provider_error() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = {
        "referencefiles": [{"file_extension": "md"}]
    }
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceError, match="referencefile payload missing id"):
        await provider.list_artifacts("AGRKB:101")


@pytest.mark.asyncio
async def test_source_pdf_null_mods_map_to_global_for_inheritance() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.by_md5_payload = [
        {
            "referencefile_id": 10,
            "reference_curie": "AGRKB:101",
            "display_name": "source.pdf",
            "file_class": "main",
            "file_extension": "pdf",
            "referencefile_mods": [{"mod_abbreviation": None}],
            "converted_referencefiles": [
                {
                    "referencefile_id": 11,
                    "display_name": "converted.md",
                    "file_class": "converted_merged_main",
                    "file_extension": "md",
                    "referencefile_mods": [{"mod_abbreviation": None}],
                }
            ],
        }
    ]
    provider = provider_from_fake(fake_client)

    source_artifact, converted_artifact = await provider.find_artifacts_by_checksum(
        "abc123"
    )

    assert source_artifact.access_policy.scope is SourceAccessScope.ANY_GROUP
    assert converted_artifact.access_policy.scope is SourceAccessScope.ANY_GROUP


@pytest.mark.asyncio
async def test_empty_mod_payload_does_not_infer_global_access() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.by_md5_payload = [
        {
            "referencefile_id": 10,
            "reference_curie": "AGRKB:101",
            "display_name": "source.pdf",
            "file_class": "main",
            "file_extension": "pdf",
            "referencefile_mods": [{}],
        }
    ]
    provider = provider_from_fake(fake_client)

    artifacts = await provider.find_artifacts_by_checksum("abc123")

    assert artifacts[0].access_policy.scope is SourceAccessScope.UNKNOWN


@pytest.mark.asyncio
async def test_bare_mod_string_does_not_create_access_entitlement() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.by_md5_payload = [
        {
            "referencefile_id": 10,
            "reference_curie": "AGRKB:101",
            "display_name": "source.pdf",
            "file_class": "main",
            "file_extension": "pdf",
            "referencefile_mods": ["FB"],
        }
    ]
    provider = provider_from_fake(fake_client)

    artifacts = await provider.find_artifacts_by_checksum("abc123")

    assert artifacts[0].access_policy.scope is SourceAccessScope.UNKNOWN
    assert artifacts[0].access_policy.group_ids == ()
    assert not source_artifact_is_authorized(
        artifacts[0], authorized_group_ids=("FB",)
    )


# ALL-1543: AI Curation's file-access rule matches ABC's ``download_file``:
# open-access reference, OR a no-MOD (null) entry on the source PDF, OR the
# curator's MOD among the file's entries. Payloads below follow ABC's
# ``ReferencefileSchemaRelated`` (show_all), ``ReferencefileByMd5MatchSchema``
# (by_md5) and ``ReferenceSchemaShow`` (reference record) shapes.


def _abc_mod_rows(*mod_abbreviations: str | None) -> list[dict[str, Any]]:
    return [
        {"referencefile_mod_id": 7000 + index, "mod_abbreviation": mod}
        for index, mod in enumerate(mod_abbreviations)
    ]


def _abc_show_all_main_pdf(
    referencefile_id: int,
    *mods: str | None,
    display_name: str = "WBPaper00067001",
) -> dict[str, Any]:
    return {
        "referencefile_id": referencefile_id,
        "display_name": display_name,
        "file_class": "main",
        "file_publication_status": "final",
        "file_extension": "pdf",
        "pdf_type": "pdf",
        "md5sum": f"md5-{referencefile_id}",
        "is_annotation": False,
        "referencefile_mods": _abc_mod_rows(*mods),
    }


def _abc_by_md5_main_pdf(
    *mods: str | None,
    open_access: bool = False,
) -> dict[str, Any]:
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
        "referencefile_mods": _abc_mod_rows(*mods),
        "converted_referencefiles": [
            {
                "referencefile_id": 11,
                "display_name": "WBPaper00067001_merged",
                "file_class": "converted_merged_main",
                "file_extension": "md",
            }
        ],
    }


def _abc_reference_record(
    *,
    copyright_license_open_access: bool | None = None,
    copyright_license_name: str | None = None,
) -> dict[str, Any]:
    return {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "A WormBase paper",
        "cross_references": [
            {"curie": "PMID:41000001", "curie_prefix": "PMID", "is_obsolete": False},
            {
                "curie": "WB:WBPaper00067001",
                "curie_prefix": "WB",
                "is_obsolete": False,
            },
        ],
        "copyright_license_name": copyright_license_name,
        "copyright_license_open_access": copyright_license_open_access,
    }


@pytest.mark.asyncio
async def test_source_pdf_null_and_named_mod_maps_to_any_group() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf(None, "WB")]
    provider = provider_from_fake(fake_client)

    source_artifact, converted_artifact = await provider.find_artifacts_by_checksum(
        "abc123"
    )

    assert source_artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.ANY_GROUP
    )
    assert converted_artifact.access_policy == source_artifact.access_policy
    assert source_artifact_is_authorized(source_artifact, authorized_group_ids=("FB",))
    assert source_artifact_is_authorized(source_artifact, authorized_group_ids=("WB",))
    # ABC refuses a caller with no MOD access the no-MOD grant.
    assert not source_artifact_is_authorized(source_artifact, authorized_group_ids=())


@pytest.mark.asyncio
async def test_listed_source_pdf_null_and_named_mod_maps_to_any_group() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, None, "WB"),
    ]
    provider = provider_from_fake(fake_client)

    (artifact,) = await provider.list_artifacts("AGRKB:101")

    assert artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.ANY_GROUP
    )


@pytest.mark.asyncio
async def test_source_pdf_with_only_named_mods_stays_restricted_to_them() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, "WB", "ZFIN"),
    ]
    provider = provider_from_fake(fake_client)

    (artifact,) = await provider.list_artifacts("AGRKB:101")

    assert artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.RESTRICTED,
        group_ids=("WB", "ZFIN"),
    )
    assert not source_artifact_is_authorized(artifact, authorized_group_ids=("FB",))
    assert source_artifact_is_authorized(artifact, authorized_group_ids=("ZFIN",))


@pytest.mark.asyncio
async def test_source_pdf_without_mod_entries_stays_unknown_and_denied() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf()]
    provider = provider_from_fake(fake_client)

    source_artifact, _converted = await provider.find_artifacts_by_checksum("abc123")

    assert source_artifact.access_policy.scope is SourceAccessScope.UNKNOWN
    assert not source_artifact_is_authorized(
        source_artifact, authorized_group_ids=("WB",)
    )


@pytest.mark.asyncio
async def test_null_mod_on_converted_row_is_still_not_an_access_grant() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        {
            "referencefile_id": 6001,
            "display_name": "WBPaper00067001_merged",
            "file_class": "converted_merged_main",
            "file_publication_status": "final",
            "file_extension": "md",
            "md5sum": "md5-6001",
            "is_annotation": False,
            "referencefile_mods": _abc_mod_rows(None, "WB"),
        }
    ]
    provider = provider_from_fake(fake_client)

    (artifact,) = await provider.list_artifacts("AGRKB:101")

    assert artifact.role is SourceArtifactRole.CONVERTED_TEXT
    assert artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.RESTRICTED,
        group_ids=("WB",),
    )


@pytest.mark.asyncio
async def test_checksum_open_access_reference_maps_named_mod_pdf_to_global() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=True
    )
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf("WB", open_access=True)]
    provider = provider_from_fake(fake_client)

    source_artifact, converted_artifact = await provider.find_artifacts_by_checksum(
        "abc123"
    )

    assert source_artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.GLOBAL
    )
    assert converted_artifact.access_policy == source_artifact.access_policy
    # ABC serves open-access files even to a caller with no MOD access.
    assert source_artifact_is_authorized(source_artifact, authorized_group_ids=())
    assert source_artifact.metadata["external_ids"] == {
        "pmid": "41000001",
        "cross_references": ["PMID:41000001", "WB:WBPaper00067001"],
    }


@pytest.mark.asyncio
async def test_checksum_open_access_reference_maps_entryless_pdf_to_global() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=True
    )
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf(open_access=True)]
    provider = provider_from_fake(fake_client)

    source_artifact, _converted = await provider.find_artifacts_by_checksum("abc123")

    assert source_artifact.access_policy.scope is SourceAccessScope.GLOBAL
    assert source_artifact.metadata["external_ids"] == {
        "pmid": "41000001",
        "cross_references": ["PMID:41000001", "WB:WBPaper00067001"],
    }


@pytest.mark.asyncio
async def test_restricted_checksum_match_reuses_single_reference_lookup_for_pmid_and_doi(
    monkeypatch,
) -> None:
    fake_client = FakeABCLiteratureClient()
    reference_payload = _abc_reference_record(
        copyright_license_name="Closed license",
        copyright_license_open_access=False,
    )
    reference_payload["cross_references"] = [
        {"curie": "PMID:41000001", "curie_prefix": "PMID", "is_obsolete": False},
        {"curie": "DOI:10.1234/restricted-paper", "curie_prefix": "DOI", "is_obsolete": False},
        {"curie": "WB:WBPaper00067001", "curie_prefix": "WB", "is_obsolete": False},
    ]
    fake_client.show_reference_payload = reference_payload
    first_row = _abc_by_md5_main_pdf("FB", open_access=False)
    duplicate_curie_row = first_row | {"referencefile_id": 20, "converted_referencefiles": []}
    fake_client.by_md5_payload = [first_row, duplicate_curie_row]
    provider = provider_from_fake(fake_client)
    resolve_spy = AsyncMock(wraps=provider.resolve_reference)
    monkeypatch.setattr(provider, "resolve_reference", resolve_spy)

    artifacts = await provider.find_artifacts_by_checksum(
        "abc123", request_bearer_token="curator-token"
    )

    resolve_spy.assert_awaited_once_with("AGRKB:101", request_bearer_token="curator-token")
    assert fake_client.calls == [
        (
            "lookup_referencefile_by_md5",
            {"md5sum": "abc123", "request_bearer_token": "curator-token"},
        ),
        (
            "show_reference",
            {"reference": "AGRKB:101", "request_bearer_token": "curator-token"},
        ),
    ]
    expected_external_ids = {
        "pmid": "41000001",
        "doi": "10.1234/restricted-paper",
        "cross_references": [
            "PMID:41000001",
            "DOI:10.1234/restricted-paper",
            "WB:WBPaper00067001",
        ],
    }
    assert artifacts[0].metadata["external_ids"] == expected_external_ids
    assert artifacts[2].metadata["external_ids"] == expected_external_ids


@pytest.mark.asyncio
async def test_open_access_checksum_match_fetches_reference_once_for_pmid_and_doi(
    monkeypatch,
) -> None:
    fake_client = FakeABCLiteratureClient()
    reference_payload = _abc_reference_record(copyright_license_open_access=True)
    reference_payload["cross_references"] = [
        {"curie": "PMID:41000002", "curie_prefix": "PMID", "is_obsolete": False},
        {"curie": "DOI:10.1234/open-paper", "curie_prefix": "DOI", "is_obsolete": False},
        {"curie": "WB:WBPaper00067001", "curie_prefix": "WB", "is_obsolete": False},
    ]
    fake_client.show_reference_payload = reference_payload
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf("WB", open_access=True)]
    provider = provider_from_fake(fake_client)
    resolve_spy = AsyncMock(wraps=provider.resolve_reference)
    monkeypatch.setattr(provider, "resolve_reference", resolve_spy)

    source_artifact, _converted = await provider.find_artifacts_by_checksum(
        "abc123", request_bearer_token="curator-token"
    )

    resolve_spy.assert_awaited_once_with("AGRKB:101", request_bearer_token="curator-token")
    assert fake_client.calls == [
        (
            "lookup_referencefile_by_md5",
            {"md5sum": "abc123", "request_bearer_token": "curator-token"},
        ),
        (
            "show_reference",
            {"reference": "AGRKB:101", "request_bearer_token": "curator-token"},
        ),
    ]
    assert source_artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.GLOBAL
    )
    assert source_artifact.metadata["external_ids"] == {
        "pmid": "41000002",
        "doi": "10.1234/open-paper",
        "cross_references": [
            "PMID:41000002",
            "DOI:10.1234/open-paper",
            "WB:WBPaper00067001",
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("open_access", [False, True], ids=["restricted", "open_access"])
@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (503, DocumentSourceError),
        (404, DocumentSourceReferenceNotFound),
    ],
)
async def test_checksum_lookup_propagates_reference_lookup_failure_without_fallback(
    monkeypatch,
    open_access: bool,
    status_code: int,
    expected_exc: type[DocumentSourceError],
) -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.by_md5_payload = [_abc_by_md5_main_pdf("FB", open_access=open_access)]
    monkeypatch.setattr(
        fake_client,
        "show_reference",
        AsyncMock(
            side_effect=ABCLiteratureHTTPError(
                f"ABC Literature returned HTTP {status_code}",
                status_code=status_code,
                endpoint="/reference/AGRKB:101",
            )
        ),
    )

    with pytest.raises(expected_exc):
        await provider_from_fake(fake_client).find_artifacts_by_checksum(
            "abc123", request_bearer_token="curator-token"
        )


@pytest.mark.asyncio
async def test_listing_uses_open_access_from_the_resolved_reference_record() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=True
    )
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, "WB"),
    ]
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("AGRKB:101")
    (artifact,) = await provider.list_artifacts(reference)

    assert artifact.access_policy == SourceAccessPolicy(scope=SourceAccessScope.GLOBAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("open_access", [False, None])
async def test_listing_without_open_access_reference_keeps_mod_rule(
    open_access: bool | None,
) -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=open_access
    )
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, "WB"),
    ]
    provider = provider_from_fake(fake_client)

    reference = await provider.resolve_reference("AGRKB:101")
    (artifact,) = await provider.list_artifacts(reference)

    assert artifact.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.RESTRICTED,
        group_ids=("WB",),
    )


@pytest.mark.asyncio
async def test_identifier_import_of_null_and_wb_pdf_is_ready_for_non_wb_curator() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001",
        reference_curie="AGRKB:101",
        title="A WormBase paper",
    )
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, None, "WB"),
    ]
    provider = provider_from_fake(fake_client)

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:41000001",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is not ReferenceImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"


@pytest.mark.asyncio
async def test_identifier_import_of_open_access_wb_pdf_is_ready_for_non_wb_curator() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001",
        reference_curie="AGRKB:101",
        title="A WormBase paper",
    )
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=True
    )
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, "WB"),
    ]
    provider = provider_from_fake(fake_client)

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:41000001",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"


@pytest.mark.asyncio
async def test_identifier_import_of_wb_only_pdf_stays_denied_for_non_wb_curator() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001",
        reference_curie="AGRKB:101",
        title="A WormBase paper",
    )
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, "WB"),
    ]
    provider = provider_from_fake(fake_client)

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:41000001",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None


async def _two_shared_pdf_decision(
    authorized_group_ids: tuple[str, ...],
    *,
    first_pdf_mods: tuple[str | None, ...] = (None, "WB"),
):
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001",
        reference_curie="AGRKB:101",
        title="A WormBase paper",
    )
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        _abc_show_all_main_pdf(5001, *first_pdf_mods, display_name="WBPaper00067001"),
        _abc_show_all_main_pdf(5002, None, display_name="PMC12000001"),
    ]
    provider = provider_from_fake(fake_client)
    return await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider,
        identifier="PMID:41000001",
        authorized_group_ids=authorized_group_ids,
        allow_conversion_request=False,
    )


@pytest.mark.asyncio
async def test_two_shared_pdfs_still_prefer_the_curators_mod_pdf() -> None:
    decision = await _two_shared_pdf_decision(("WB",))

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"


@pytest.mark.asyncio
async def test_two_shared_pdfs_prefer_the_no_mod_only_pdf_for_other_curators() -> None:
    # AI Curation's own tie-break below ABC's precedence: the general no-MOD
    # copy beats a no-MOD PDF that also names another MOD.
    decision = await _two_shared_pdf_decision(("FB",))

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5002"


@pytest.mark.asyncio
async def test_two_no_mod_only_pdfs_remain_ambiguous() -> None:
    decision = await _two_shared_pdf_decision(("FB",), first_pdf_mods=(None,))

    assert decision.status is ReferenceImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.metadata == {"match_count": 2}


async def _identifier_decision(
    referencefiles: list[dict[str, Any]],
    authorized_group_ids: tuple[str, ...],
    **reference_fields: Any,
):
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001",
        reference_curie="AGRKB:101",
        title="A WormBase paper",
    )
    fake_client.show_reference_payload = _abc_reference_record(**reference_fields)
    fake_client.show_referencefiles_payload = referencefiles  # type: ignore[assignment]
    provider = provider_from_fake(fake_client)
    return await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.SERVICE,
        provider=provider,
        identifier="PMID:41000001",
        authorized_group_ids=authorized_group_ids,
        allow_conversion_request=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mods", [(None,), (None, "WB")])
async def test_caller_without_groups_is_denied_no_mod_pdfs(
    mods: tuple[str | None, ...],
) -> None:
    decision = await _identifier_decision([_abc_show_all_main_pdf(5001, *mods)], ())

    assert decision.status is ReferenceImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mods", [(None,), (None, "WB")])
async def test_caller_with_any_group_is_allowed_no_mod_pdfs(
    mods: tuple[str | None, ...],
) -> None:
    decision = await _identifier_decision(
        [_abc_show_all_main_pdf(5001, *mods)], ("SGD",)
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"


@pytest.mark.asyncio
async def test_caller_without_groups_is_allowed_open_access_pdfs() -> None:
    decision = await _identifier_decision(
        [_abc_show_all_main_pdf(5001, "WB")],
        (),
        copyright_license_name="CC BY",
        copyright_license_open_access=True,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY


@pytest.mark.asyncio
@pytest.mark.parametrize("mods", [("WB",), (None,), (None, "WB")])
async def test_license_with_unset_open_access_refuses_every_caller(
    mods: tuple[str | None, ...],
) -> None:
    # ABC's download_file: a license whose open_access is NULL leaves the
    # permission unset, skips the MOD checks and refuses the download.
    decision = await _identifier_decision(
        [_abc_show_all_main_pdf(5001, *mods)],
        ("WB",),
        copyright_license_name="Some license",
        copyright_license_open_access=None,
    )

    assert decision.status is ReferenceImportDecisionStatus.ACCESS_DENIED


@pytest.mark.asyncio
async def test_closed_license_keeps_the_mod_rule() -> None:
    decision = await _identifier_decision(
        [_abc_show_all_main_pdf(5001, "WB")],
        ("WB",),
        copyright_license_name="Closed license",
        copyright_license_open_access=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY


def _abc_show_all_supplement_pdf(referencefile_id: int, *mods: str | None) -> dict[str, Any]:
    return {
        **_abc_show_all_main_pdf(referencefile_id, *mods, display_name="supp1"),
        "file_class": "supplement",
    }


@pytest.mark.asyncio
async def test_lone_accessible_supplement_is_never_imported_as_the_paper() -> None:
    decision = await _identifier_decision(
        [
            _abc_show_all_main_pdf(5001, "WB"),
            _abc_show_all_supplement_pdf(5002, None, "WB"),
        ],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.ACCESS_DENIED
    assert decision.selected is None


@pytest.mark.asyncio
async def test_lone_accessible_supplement_alone_is_not_a_candidate() -> None:
    decision = await _identifier_decision(
        [_abc_show_all_supplement_pdf(5002, None)],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.NO_SOURCE_ARTIFACT
    assert decision.selected is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [{"pdf_type": "ocr"}, {"pdf_type": "tif"}, {"file_publication_status": "temp"}],
)
async def test_lone_non_standard_main_pdf_still_imports(overrides: dict[str, str]) -> None:
    decision = await _identifier_decision(
        [
            {**_abc_show_all_main_pdf(5001, None), **overrides},
            _abc_show_all_supplement_pdf(5002, None),
        ],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"


@pytest.mark.asyncio
async def test_standard_final_pdf_main_wins_over_an_ocr_main() -> None:
    decision = await _identifier_decision(
        [
            {**_abc_show_all_main_pdf(5001, None), "pdf_type": "ocr"},
            _abc_show_all_main_pdf(5003, None, display_name="PMC12000001"),
        ],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5003"


def test_reference_source_artifact_contract_accepts_any_main_class_pdf() -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())

    def _pdf(
        artifact_format: SourceArtifactFormat = SourceArtifactFormat.PDF,
        **metadata: str,
    ) -> SourceArtifact:
        return SourceArtifact(
            provider="abc_literature",
            artifact_id="pdf",
            role=SourceArtifactRole.SOURCE_PDF,
            artifact_format=artifact_format,
            metadata={
                "file_class": "main",
                "file_publication_status": "final",
                "pdf_type": "pdf",
                **metadata,
            },
        )

    assert provider.is_reference_source_artifact(_pdf()) is True
    assert provider.is_reference_source_artifact(_pdf(pdf_type="ocr")) is True
    assert provider.is_reference_source_artifact(_pdf(file_publication_status="temp")) is True
    assert provider.is_reference_source_artifact(_pdf(file_class="supplement")) is False
    assert (
        provider.is_reference_source_artifact(_pdf(SourceArtifactFormat.UNKNOWN)) is False
    )


@pytest.mark.asyncio
async def test_listed_main_html_row_is_not_a_candidate() -> None:
    decision = await _identifier_decision(
        [{**_abc_show_all_main_pdf(5001, None), "file_extension": "html"}],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.NO_SOURCE_ARTIFACT


def _ocr_main(referencefile_id: int, *mods: str | None) -> dict[str, Any]:
    return {
        **_abc_show_all_main_pdf(referencefile_id, *mods, display_name=f"scan{referencefile_id}"),
        "pdf_type": "ocr",
    }


@pytest.mark.asyncio
async def test_non_standard_mains_prefer_the_curators_mod() -> None:
    decision = await _identifier_decision(
        [_ocr_main(5001, "WB"), _ocr_main(5002, None)],
        ("WB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"


@pytest.mark.asyncio
async def test_non_standard_mains_prefer_the_no_mod_only_copy() -> None:
    decision = await _identifier_decision(
        [_ocr_main(5001, None, "WB"), _ocr_main(5002, None)],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5002"


@pytest.mark.asyncio
async def test_two_no_mod_only_non_standard_mains_remain_ambiguous() -> None:
    decision = await _identifier_decision(
        [_ocr_main(5001, None), _ocr_main(5002, None)],
        ("FB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.AMBIGUOUS_MATCH
    assert decision.metadata == {"match_count": 2}


@pytest.mark.asyncio
async def test_standard_no_mod_pdf_beats_the_curators_mod_ocr_main() -> None:
    decision = await _identifier_decision(
        [_ocr_main(5001, "WB"), _abc_show_all_main_pdf(5002, None)],
        ("WB",),
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5002"


# KANBAN-1976 / ALL-1460 P2: rows below follow ABC's flat ``show_all`` shape
# (``ReferencefileSchemaRelated``): one row per file, and a converted text row
# names its original in ``source`` (null when ABC cannot resolve it).


def _abc_show_all_row(
    referencefile_id: int,
    *mods: str | None,
    file_class: str,
    file_extension: str,
    display_name: str,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "referencefile_id": referencefile_id,
        "reference_id": 101,
        "display_name": display_name,
        "file_class": file_class,
        "file_publication_status": "final",
        "file_extension": file_extension,
        "pdf_type": None,
        "md5sum": f"md5-{referencefile_id}",
        "is_annotation": False,
        "referencefile_mods": _abc_mod_rows(*mods),
        "source": source,
    }


def _abc_source(row: dict[str, Any]) -> dict[str, Any]:
    """ABC ``_source_dict`` of an original row."""

    return {
        key: row[key]
        for key in ("referencefile_id", "display_name", "file_class", "file_extension", "md5sum")
    }


def _office_supplement_pair(
    original_id: int,
    *mods: str | None,
    extension: str = "xlsx",
    converted_mods: tuple[str | None, ...] | None = None,
) -> list[dict[str, Any]]:
    original = _abc_show_all_row(
        original_id,
        *mods,
        file_class="supplement",
        file_extension=extension,
        display_name="Table_S1",
    )
    converted = _abc_show_all_row(
        original_id + 1,
        *(mods if converted_mods is None else converted_mods),
        file_class="converted_merged_supplement",
        file_extension="md",
        display_name=f"Table_S1_{extension}",
        source=_abc_source(original),
    )
    return [original, converted]


async def _list_with_reference(
    rows: list[dict[str, Any]],
    *,
    copyright_license_open_access: bool | None = None,
    copyright_license_name: str | None = None,
) -> list[SourceArtifact]:
    fake_client = FakeABCLiteratureClient()
    fake_client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=copyright_license_open_access,
        copyright_license_name=copyright_license_name,
    )
    fake_client.show_referencefiles_payload = rows  # type: ignore[assignment]
    provider = provider_from_fake(fake_client)
    reference = await provider.resolve_reference("AGRKB:101")
    return await provider.list_artifacts(reference)


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["xlsx", "xlsm", "docx", "docm"])
async def test_office_supplement_maps_to_supplement_role_and_links_its_converted_text(
    extension: str,
) -> None:
    original, converted = await _list_with_reference(
        _office_supplement_pair(8001, None, extension=extension)
    )

    assert original.role is SourceArtifactRole.SOURCE_SUPPLEMENT
    assert original.parent_artifact_id is None
    assert converted.role is SourceArtifactRole.CONVERTED_TEXT
    assert converted.artifact_format is SourceArtifactFormat.MARKDOWN
    assert converted.parent_artifact_id == "8001"
    assert converted.reference_id == "101"


@pytest.mark.asyncio
async def test_no_mod_xlsx_and_its_converted_row_are_readable_by_any_group() -> None:
    original, converted = await _list_with_reference(_office_supplement_pair(8001, None))

    assert original.access_policy == SourceAccessPolicy(scope=SourceAccessScope.ANY_GROUP)
    assert converted.access_policy == original.access_policy
    for group in ("FB", "MGI", "WB"):
        assert source_artifact_is_authorized(converted, authorized_group_ids=(group,))
    # ABC's no-MOD grant needs some MOD access; a caller with none is refused.
    assert not source_artifact_is_authorized(converted, authorized_group_ids=())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("license_name", "open_access"), [(None, None), ("Closed license", False)]
)
async def test_mod_restricted_docx_on_a_not_open_access_reference_is_denied_to_another_mod(
    license_name: str | None, open_access: bool | None
) -> None:
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    artifacts = await _list_with_reference(
        [main_pdf, *_office_supplement_pair(8001, "WB", extension="docx")],
        copyright_license_name=license_name,
        copyright_license_open_access=open_access,
    )
    main, docx, converted = artifacts

    assert source_artifact_is_authorized(main, authorized_group_ids=("FB",))
    assert docx.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.RESTRICTED, group_ids=("WB",)
    )
    assert not source_artifact_is_authorized(docx, authorized_group_ids=("FB",))
    assert not source_artifact_is_authorized(converted, authorized_group_ids=("FB",))
    assert source_artifact_is_authorized(converted, authorized_group_ids=("WB",))


@pytest.mark.asyncio
async def test_mod_restricted_docx_on_an_open_access_reference_is_readable_by_any_caller() -> None:
    _docx, converted = await _list_with_reference(
        _office_supplement_pair(8001, "WB", extension="docx"),
        copyright_license_name="Open license",
        copyright_license_open_access=True,
    )

    assert converted.access_policy == SourceAccessPolicy(scope=SourceAccessScope.GLOBAL)
    assert source_artifact_is_authorized(converted, authorized_group_ids=("FB",))
    assert source_artifact_is_authorized(converted, authorized_group_ids=())


@pytest.mark.asyncio
async def test_license_with_unset_open_access_refuses_a_no_mod_supplement() -> None:
    original, converted = await _list_with_reference(
        _office_supplement_pair(8001, None),
        copyright_license_name="Named license",
        copyright_license_open_access=None,
    )

    assert original.access_policy.scope is SourceAccessScope.UNKNOWN
    assert not source_artifact_is_authorized(converted, authorized_group_ids=("WB",))


@pytest.mark.asyncio
async def test_converted_supplement_reports_its_own_rule_and_its_originals_id() -> None:
    # Original restricted to WB; the converted row has a no-MOD row of its own.
    # The row reports ABC's rule for itself; the original's stricter rule stays
    # on the original, which the link names. A reader checks both separately.
    original, converted = await _list_with_reference(
        _office_supplement_pair(8001, "WB", converted_mods=(None,))
    )

    assert converted.parent_artifact_id == original.artifact_id == "8001"
    assert converted.access_policy == SourceAccessPolicy(scope=SourceAccessScope.ANY_GROUP)
    assert original.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.RESTRICTED, group_ids=("WB",)
    )
    assert source_artifact_is_authorized(converted, authorized_group_ids=("FB",))
    assert not source_artifact_is_authorized(original, authorized_group_ids=("FB",))


@pytest.mark.asyncio
async def test_converted_supplement_with_null_source_is_never_offered() -> None:
    original, converted = _office_supplement_pair(8001, None)
    converted["source"] = None

    artifacts = await _list_with_reference([original, converted])

    assert [artifact.artifact_id for artifact in artifacts] == ["8001"]


@pytest.mark.asyncio
async def test_converted_supplement_naming_an_unlisted_source_is_left_out_and_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from agr_ai_curation_alliance.document_sources import abc_literature

    reports: list[dict[str, Any]] = []

    def _report(exc: BaseException, **kwargs: Any) -> bool:
        reports.append({"message": str(exc), **kwargs})
        return True

    monkeypatch.setattr(abc_literature, "report_runtime_exception", _report)
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    _original, orphan = _office_supplement_pair(8001, None)
    orphan["display_name"] = "Secret_Title_S1_xlsx"
    kept_original, kept_converted = _office_supplement_pair(8101, None)

    with caplog.at_level("WARNING", logger=abc_literature.__name__):
        artifacts = await _list_with_reference(
            [main_pdf, orphan, kept_original, kept_converted]
        )

    assert [artifact.artifact_id for artifact in artifacts] == ["5001", "8101", "8102"]
    warning = next(record for record in caplog.records if "left out" in record.getMessage())
    assert "8002" in warning.getMessage() and "8001" in warning.getMessage()
    assert getattr(warning, "sentry_skip_event", False) is True
    (report,) = reports
    assert report["component"] == "document_source"
    assert report["operation"] == "converted_source_not_listed"
    assert report["level"] == "warning"
    assert report["fingerprint"] == ("document_source", "converted_source_not_listed")
    # Only hashed ids reach Sentry: no raw ids, file names or reference.
    flattened = repr(report)
    for raw in ("8002", "8001", "Secret_Title", "AGRKB:101"):
        assert raw not in flattened
    assert set(report["context"]) == {"artifact_id_hash", "source_artifact_id_hash"}
    assert all(report["context"].values())


@pytest.mark.asyncio
async def test_pre_sync_converted_supplement_reports_its_own_narrower_rule() -> None:
    # Before ABC syncs a converted row's MOD links from its source, the row can
    # name only WB while its PDF has a no-MOD row. ABC's download check uses
    # the row's own WB rule, so that is what the row reports; the PDF keeps its
    # own wider rule and is named by the link.
    pdf = _abc_show_all_row(
        8101, None, file_class="supplement", file_extension="pdf", display_name="Data_S2"
    )
    converted = _abc_show_all_row(
        8102,
        "WB",
        file_class="converted_merged_supplement",
        file_extension="md",
        display_name="Data_S2_merged",
        source=_abc_source(pdf),
    )

    source, text = await _list_with_reference([pdf, converted])

    assert source.role is SourceArtifactRole.SOURCE_PDF
    assert source.access_policy == SourceAccessPolicy(scope=SourceAccessScope.ANY_GROUP)
    assert text.parent_artifact_id == "8101"
    assert text.access_policy == SourceAccessPolicy(
        scope=SourceAccessScope.RESTRICTED, group_ids=("WB",)
    )
    assert not source_artifact_is_authorized(text, authorized_group_ids=("FB",))


@pytest.mark.asyncio
async def test_converted_supplement_follows_the_reference_license_like_its_original() -> None:
    original, converted = await _list_with_reference(
        _office_supplement_pair(8001, "WB", converted_mods=("WB",)),
        copyright_license_name="Named license",
        copyright_license_open_access=None,
    )

    assert original.access_policy.scope is SourceAccessScope.UNKNOWN
    assert converted.access_policy.scope is SourceAccessScope.UNKNOWN


@pytest.mark.asyncio
async def test_large_data_file_and_unconverted_supplements_keep_their_roles() -> None:
    htp = _abc_show_all_row(
        8201, None, file_class="htp_supplement", file_extension="xlsx", display_name="Data_S3"
    )
    csv = _abc_show_all_row(
        8202, None, file_class="supplement", file_extension="csv", display_name="Data_S4"
    )

    htp_artifact, csv_artifact = await _list_with_reference([htp, csv])

    assert htp_artifact.role is SourceArtifactRole.UNKNOWN
    assert csv_artifact.role is SourceArtifactRole.UNKNOWN
    # Originals carry ABC's no-MOD grant whatever their class.
    assert htp_artifact.access_policy.scope is SourceAccessScope.ANY_GROUP


@pytest.mark.asyncio
async def test_main_paper_import_is_unchanged_for_a_one_pdf_paper_with_supplements() -> None:
    main_pdf = {**_abc_show_all_main_pdf(5001, None, display_name="paper_main"), "source": None}
    main_text = _abc_show_all_row(
        5002,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001", reference_curie="AGRKB:101", title="A paper"
    )
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        main_pdf, main_text, *_office_supplement_pair(8001, None),
    ]

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider_from_fake(fake_client),
        identifier="PMID:41000001",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "5002"
    assert decision.selected.provider_metadata_artifacts == ()


def _figure_metadata_row(referencefile_id: int, file_class: str, display_name: str) -> dict[str, Any]:
    return _abc_show_all_row(
        referencefile_id,
        None,
        file_class=file_class,
        file_extension="json",
        display_name=display_name,
    )


@pytest.mark.asyncio
async def test_main_paper_without_its_own_figure_metadata_gets_no_supplement_sidecars() -> None:
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    artifacts = await _list_with_reference(
        [
            main_pdf,
            _figure_metadata_row(9001, "converted_supplement_figure_metadata", "Data_S2_image_1"),
        ]
    )
    provider = provider_from_fake(FakeABCLiteratureClient())

    assert provider.provider_metadata_artifacts_for_source(artifacts[0], artifacts) == ()


@pytest.mark.asyncio
async def test_main_paper_gets_no_sidecars_named_for_another_file() -> None:
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    artifacts = await _list_with_reference(
        [
            main_pdf,
            _figure_metadata_row(9001, "converted_main_figure_metadata", "other_main_image_1"),
            _figure_metadata_row(9002, "converted_main_figure_metadata", "paper_main_image_1"),
        ]
    )
    provider = provider_from_fake(FakeABCLiteratureClient())

    sidecars = provider.provider_metadata_artifacts_for_source(artifacts[0], artifacts)

    assert [artifact.artifact_id for artifact in sidecars] == ["9002"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (404, "DocumentSourceArtifactNotFound"),
        (502, "DocumentSourceUnavailable"),
        (503, "DocumentSourceUnavailable"),
        (504, "DocumentSourceUnavailable"),
    ],
)
async def test_download_maps_missing_file_and_unreachable_abc_to_their_own_errors(
    status: int, error_type: str
) -> None:
    from src.lib.document_sources import models

    fake_client = FakeABCLiteratureClient()
    fake_client.download_error = ABCLiteratureHTTPError(
        f"ABC Literature returned HTTP {status}",
        status_code=status,
        endpoint="/reference/referencefile/download_file/55",
    )

    with pytest.raises(getattr(models, error_type)) as caught:
        await provider_from_fake(fake_client).download_artifact("55")

    assert not isinstance(caught.value, DocumentSourceAccessDenied)


@pytest.mark.asyncio
async def test_download_before_abc_reports_missing_files_stays_a_generic_failure() -> None:
    from src.lib.document_sources.models import (
        DocumentSourceArtifactNotFound,
        DocumentSourceUnavailable,
    )

    fake_client = FakeABCLiteratureClient()
    fake_client.download_error = ABCLiteratureHTTPError(
        "ABC Literature returned HTTP 500",
        status_code=500,
        endpoint="/reference/referencefile/download_file/55",
    )

    with pytest.raises(DocumentSourceError) as caught:
        await provider_from_fake(fake_client).download_artifact("55")

    assert type(caught.value) is DocumentSourceError
    assert not isinstance(caught.value, (DocumentSourceArtifactNotFound, DocumentSourceUnavailable))


@pytest.mark.asyncio
async def test_download_passes_the_cap_to_the_client() -> None:
    fake_client = FakeABCLiteratureClient()
    fake_client.download_referencefile = AsyncMock(return_value=b"text")  # type: ignore[method-assign]

    await provider_from_fake(fake_client).download_artifact(
        "55", request_bearer_token="curator-token", max_bytes=1000
    )

    fake_client.download_referencefile.assert_awaited_once_with(
        "55", request_bearer_token="curator-token", max_bytes=1000
    )


@pytest.mark.asyncio
async def test_oversized_download_stops_mid_stream_with_its_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from src.lib.openai_agents.config import get_document_file_max_converted_text_bytes

    monkeypatch.setenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "15")

    from agr_ai_curation_alliance.literature.client import (
        ABCLiteratureClient,
        ABCLiteratureClientConfig,
    )
    from src.lib.document_sources.models import DocumentSourceArtifactTooLarge

    class _Stream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.reads = 0
            self.closed = False

        async def __aiter__(self):
            for chunk in (b"| a | b |\n", b"| 1 | 2 |\n", b"never read"):
                self.reads += 1
                yield chunk

        async def aclose(self) -> None:
            self.closed = True

    stream = _Stream()
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=stream))
    async with httpx.AsyncClient(transport=transport) as http:
        client = ABCLiteratureClient(
            ABCLiteratureClientConfig(base_url="https://literature.test"), http_client=http
        )
        provider = ABCLiteratureDocumentSourceProvider(client)

        with pytest.raises(DocumentSourceArtifactTooLarge) as caught:
            await provider.download_artifact(
                "55", max_bytes=get_document_file_max_converted_text_bytes()
            )

    assert caught.value.max_bytes == 15
    # The second chunk crosses the limit; the stream is closed before the third.
    assert stream.reads == 2
    assert stream.closed


@pytest.mark.asyncio
async def test_curator_import_keeps_todays_main_text_choice_with_nxml_and_merged_main_text() -> None:
    # P2 links only supplement text. Main-text rows stay unlinked, so a curator
    # import still takes the nXML-derived main text even though ABC names the
    # nXML row, not the PDF, as its ``source``.
    main_pdf = {**_abc_show_all_main_pdf(5001, None, display_name="paper_main"), "source": None}
    nxml = _abc_show_all_row(
        5002, None, file_class="nXML", file_extension="xml", display_name="paper_main"
    )
    nxml_text = _abc_show_all_row(
        5003,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_nxml",
        source=_abc_source(nxml),
    )
    merged_text = _abc_show_all_row(
        5004,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000001", reference_curie="AGRKB:101", title="A paper"
    )
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.show_referencefiles_payload = [  # type: ignore[assignment]
        main_pdf, nxml, nxml_text, merged_text,
    ]

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider_from_fake(fake_client),
        identifier="PMID:41000001",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.source_artifact.artifact_id == "5001"
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "5003"
    assert decision.selected.converted_artifact.parent_artifact_id is None


@pytest.mark.asyncio
async def test_two_main_pdf_paper_keeps_the_main_sidecars_of_the_text_it_imports() -> None:
    # The curator's chosen PDF was never converted; the reference-level main
    # text (and its figure metadata) comes from the other main PDF. Today's
    # behaviour keeps those main sidecars; supplement sidecars stay out.
    chosen = _abc_show_all_main_pdf(5001, None, display_name="shared_copy")
    other = _abc_show_all_main_pdf(5002, "FB", display_name="mod_copy")
    artifacts = await _list_with_reference(
        [
            chosen,
            other,
            _figure_metadata_row(9001, "converted_main_figure_metadata", "mod_copy_image_1"),
            _figure_metadata_row(9002, "converted_supplement_figure_metadata", "Data_S2_image_1"),
        ]
    )
    provider = provider_from_fake(FakeABCLiteratureClient())

    sidecars = provider.provider_metadata_artifacts_for_source(artifacts[0], artifacts)

    assert [artifact.artifact_id for artifact in sidecars] == ["9001"]


def _page_provenance_row(
    referencefile_id: int,
    *mods: str | None,
    file_class: str,
    display_name: str,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _abc_show_all_row(
        referencefile_id,
        *mods,
        file_class=file_class,
        file_extension="json",
        display_name=display_name,
        source=source,
    )


@pytest.mark.asyncio
async def test_page_provenance_rows_map_to_page_provenance_role_and_are_excluded_from_supplements() -> None:
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    supp_pdf = _abc_show_all_row(
        6001, None, file_class="supplement", file_extension="pdf", display_name="Supp_S1"
    )
    main_prov = _page_provenance_row(
        5003,
        None,
        file_class="converted_page_provenance_main",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    supp_prov = _page_provenance_row(
        6003,
        None,
        file_class="converted_page_provenance_supplement",
        display_name="Supp_S1_merged",
        source=_abc_source(supp_pdf),
    )

    artifacts = await _list_with_reference([main_pdf, supp_pdf, main_prov, supp_prov])
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}
    provider = provider_from_fake(FakeABCLiteratureClient())

    for artifact_id, expected_parent in (("5003", "5001"), ("6003", "6001")):
        prov = by_id[artifact_id]
        assert prov.role is SourceArtifactRole.PAGE_PROVENANCE
        assert prov.artifact_format is SourceArtifactFormat.JSON
        assert prov.status is SourceArtifactStatus.AVAILABLE
        assert prov.parent_artifact_id == expected_parent
        assert provider.supplement_file_category(prov) is None
        assert provider.is_main_text_artifact(prov) is False
        assert provider.is_listed_converted_supplement_text(prov) is False
        assert provider.is_reference_source_artifact(prov) is False

    assert provider.provider_metadata_artifacts_for_source(by_id["5001"], artifacts) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_prov_id", [9101, "9101"])
async def test_page_provenance_prefers_explicit_id_from_conversion_request(
    raw_prov_id: int | str,
) -> None:
    from src.lib.document_sources.import_selection import (
        page_provenance_artifact_for_converted_text,
    )

    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {
        "reference_curie": "AGRKB:101",
        "status": "converted",
        "converted_classes": ["converted_merged_main", "converted_merged_supplement"],
        "per_file_progress": [
            {
                "source": {"referencefile_id": 5001, "file_class": "main"},
                "converted": {
                    "referencefile_id": 5002,
                    "file_class": "converted_merged_main",
                    "display_name": "paper_main_merged",
                    "page_provenance_referencefile_id": raw_prov_id,
                },
                "status": "success",
            },
            {
                "source": {"referencefile_id": 6001, "file_class": "supplement"},
                "converted": {
                    "referencefile_id": 6002,
                    "file_class": "converted_merged_supplement",
                    "display_name": "Supp_S1_merged",
                    "page_provenance_referencefile_id": 9202,
                },
                "status": "success",
            },
        ],
    }
    provider = provider_from_fake(fake_client)
    conversion = await provider.request_conversion("AGRKB:101")

    main_source = SourceArtifact(
        provider="abc_literature",
        artifact_id="5001",
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        status=SourceArtifactStatus.AVAILABLE,
        reference_curie="AGRKB:101",
        display_name="paper_main",
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("FB",)),
        metadata={"file_class": "main", "file_extension": "pdf"},
    )
    main_converted = SourceArtifact(
        provider="abc_literature",
        artifact_id="5002",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_curie="AGRKB:101",
        display_name="paper_main_merged",
        metadata={"file_class": "converted_merged_main", "file_extension": "md"},
    )
    supp_source = SourceArtifact(
        provider="abc_literature",
        artifact_id="6001",
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        status=SourceArtifactStatus.AVAILABLE,
        reference_curie="AGRKB:101",
        display_name="Supp_S1",
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.ANY_GROUP),
        metadata={"file_class": "supplement", "file_extension": "pdf"},
    )
    supp_converted = SourceArtifact(
        provider="abc_literature",
        artifact_id="6002",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_curie="AGRKB:101",
        parent_artifact_id="6001",
        display_name="Supp_S1_merged",
        metadata={"file_class": "converted_merged_supplement", "file_extension": "md"},
    )

    main_prov = page_provenance_artifact_for_converted_text(
        provider=provider,
        source_artifact=main_source,
        converted_artifact=main_converted,
        conversion_result=conversion,
        bearer_kind=ProviderBearerKind.CURATOR,
        authorized_group_ids=("FB",),
    )
    supp_prov = page_provenance_artifact_for_converted_text(
        provider=provider,
        source_artifact=supp_source,
        converted_artifact=supp_converted,
        conversion_result=conversion,
        bearer_kind=ProviderBearerKind.CURATOR,
        authorized_group_ids=("FB",),
    )

    assert main_prov is not None and main_prov.artifact_id == "9101"
    assert main_prov.role is SourceArtifactRole.PAGE_PROVENANCE
    assert main_prov.access_policy == main_source.access_policy
    assert supp_prov is not None and supp_prov.artifact_id == "9202"
    assert supp_prov.role is SourceArtifactRole.PAGE_PROVENANCE
    assert supp_prov.access_policy == supp_source.access_policy
    # Unauthorized group must not receive the synthesized provenance artifact.
    assert (
        page_provenance_artifact_for_converted_text(
            provider=provider,
            source_artifact=main_source,
            converted_artifact=main_converted,
            conversion_result=conversion,
            bearer_kind=ProviderBearerKind.CURATOR,
            authorized_group_ids=("WB",),
        )
        is None
    )


@pytest.mark.asyncio
async def test_page_provenance_respects_explicit_null_from_conversion_request() -> None:
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    main_md = _abc_show_all_row(
        5002,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    stale_prov = _page_provenance_row(
        5003,
        None,
        file_class="converted_page_provenance_main",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    artifacts = await _list_with_reference([main_pdf, main_md, stale_prov])
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}

    fake_client = FakeABCLiteratureClient()
    fake_client.conversion_payload = {
        "reference_curie": "AGRKB:101",
        "status": "converted",
        "converted_classes": ["converted_merged_main"],
        "per_file_progress": [
            {
                "source": {"referencefile_id": 5001, "file_class": "main"},
                "converted": {
                    "referencefile_id": 5002,
                    "file_class": "converted_merged_main",
                    "display_name": "paper_main_merged",
                    "page_provenance_referencefile_id": None,
                },
                "status": "success",
            }
        ],
    }
    provider = provider_from_fake(fake_client)
    conversion = await provider.request_conversion("AGRKB:101")

    assert (
        provider.page_provenance_artifact_for_converted_text(
            source_artifact=by_id["5001"],
            converted_artifact=by_id["5002"],
            artifacts=artifacts,
            conversion_result=conversion,
        )
        is None
    )


@pytest.mark.asyncio
async def test_page_provenance_strict_show_all_matching_final_only_and_auth_filtering() -> None:
    fb_main = _abc_show_all_main_pdf(5001, "FB", display_name="41902664")
    pmc_main = _abc_show_all_main_pdf(5002, None, display_name="PMC13232752.1")
    pmc_merged = _abc_show_all_row(
        5010,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="PMC13232752.1_merged",
        source=_abc_source(pmc_main),
    )
    pmc_prov = _page_provenance_row(
        5011,
        None,
        file_class="converted_page_provenance_main",
        display_name="PMC13232752.1_merged",
        source=_abc_source(pmc_main),
    )
    pmc_prov_non_final = {
        **_page_provenance_row(
            5013,
            None,
            file_class="converted_page_provenance_main",
            display_name="PMC13232752.1_merged",
            source=_abc_source(pmc_main),
        ),
        "file_publication_status": "temp",
    }
    pmc_prov_wrong_name = _page_provenance_row(
        5014,
        None,
        file_class="converted_page_provenance_main",
        display_name="PMC13232752.1_merged_page_provenance",
        source=_abc_source(pmc_main),
    )
    nxml_md = _abc_show_all_row(
        5012,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="PMC13232752.1_nxml",
    )
    office_orig, office_md = _office_supplement_pair(5901, None, extension="xlsx")
    office_prov = _page_provenance_row(
        5903,
        None,
        file_class="converted_page_provenance_supplement",
        display_name=office_md["display_name"],
        source=_abc_source(office_orig),
    )
    supp1_pdf = _abc_show_all_row(
        6001, None, file_class="supplement", file_extension="pdf", display_name="Supp_S1"
    )
    supp1_md = _abc_show_all_row(
        6002,
        None,
        file_class="converted_merged_supplement",
        file_extension="md",
        display_name="Supp_S1_merged",
        source=_abc_source(supp1_pdf),
    )
    supp2_pdf = _abc_show_all_row(
        6101, None, file_class="supplement", file_extension="pdf", display_name="Supp_S2"
    )
    supp2_md = _abc_show_all_row(
        6102,
        None,
        file_class="converted_merged_supplement",
        file_extension="md",
        display_name="Supp_S2_merged",
        source=_abc_source(supp2_pdf),
    )
    supp2_prov_wb = _page_provenance_row(
        6103,
        "WB",
        file_class="converted_page_provenance_supplement",
        display_name="Supp_S2_merged",
        source=_abc_source(supp2_pdf),
    )
    # Higher-ID unauthorized provenance row must not shadow authorized lower-ID 6103.
    supp2_prov_fb_higher = _page_provenance_row(
        6104,
        "FB",
        file_class="converted_page_provenance_supplement",
        display_name="Supp_S2_merged",
        source=_abc_source(supp2_pdf),
    )

    artifacts = await _list_with_reference(
        [
            fb_main,
            pmc_main,
            pmc_merged,
            pmc_prov,
            pmc_prov_non_final,
            pmc_prov_wrong_name,
            nxml_md,
            office_orig,
            office_md,
            office_prov,
            supp1_pdf,
            supp1_md,
            supp2_pdf,
            supp2_md,
            supp2_prov_wb,
            supp2_prov_fb_higher,
        ]
    )
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}
    provider = provider_from_fake(FakeABCLiteratureClient())

    # Viewer PDF 5001 must NOT accept PDF 5002's provenance map (5011).
    assert (
        provider.page_provenance_artifact_for_converted_text(
            source_artifact=by_id["5001"],
            converted_artifact=by_id["5010"],
            artifacts=artifacts,
            authorized_group_ids=("FB",),
        )
        is None
    )
    # Viewer PDF 5002 matches exact FINAL display_name provenance 5011 (ignoring temp 5013 & wrong name 5014).
    matched_pmc = provider.page_provenance_artifact_for_converted_text(
        source_artifact=by_id["5002"],
        converted_artifact=by_id["5010"],
        artifacts=artifacts,
        authorized_group_ids=("FB",),
    )
    assert matched_pmc is not None and matched_pmc.artifact_id == "5011"

    # Non-PDF (Office) source never receives PDF page provenance.
    assert (
        provider.page_provenance_artifact_for_converted_text(
            source_artifact=by_id["5901"],
            converted_artifact=by_id["5902"],
            artifacts=artifacts,
            authorized_group_ids=("WB",),
        )
        is None
    )

    # PMC XML (_nxml) main text must never attach PDF page provenance.
    assert (
        provider.page_provenance_artifact_for_converted_text(
            source_artifact=by_id["5002"],
            converted_artifact=by_id["5012"],
            artifacts=artifacts,
            authorized_group_ids=("FB",),
        )
        is None
    )

    # Supplement S2 picks authorized WB row 6103 (higher-ID FB row 6104 does not shadow it).
    matched_supp2_wb = provider.page_provenance_artifact_for_converted_text(
        source_artifact=by_id["6101"],
        converted_artifact=by_id["6102"],
        artifacts=artifacts,
        authorized_group_ids=("WB",),
    )
    assert matched_supp2_wb is not None and matched_supp2_wb.artifact_id == "6103"
    # Supplement S1 has no provenance and must not borrow S2's.
    assert (
        provider.page_provenance_artifact_for_converted_text(
            source_artifact=by_id["6001"],
            converted_artifact=by_id["6002"],
            artifacts=artifacts,
            authorized_group_ids=("WB",),
        )
        is None
    )


@pytest.mark.asyncio
async def test_select_reference_import_candidate_attaches_page_provenance_from_show_all() -> None:
    main_pdf = _abc_show_all_main_pdf(5001, None, display_name="paper_main")
    main_md = _abc_show_all_row(
        5002,
        None,
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    main_prov = _page_provenance_row(
        5003,
        None,
        file_class="converted_page_provenance_main",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    fake_client = FakeABCLiteratureClient()
    fake_client.external_lookup_payload = _abc_external_lookup(
        "PMID:41000099", reference_curie="AGRKB:101", title="Paper with page provenance"
    )
    fake_client.show_reference_payload = _abc_reference_record()
    fake_client.show_referencefiles_payload = [main_pdf, main_md, main_prov]  # type: ignore[assignment]

    decision = await select_reference_import_candidate(
        bearer_kind=ProviderBearerKind.CURATOR,
        provider=provider_from_fake(fake_client),
        identifier="PMID:41000099",
        authorized_group_ids=("FB",),
        allow_conversion_request=False,
    )

    assert decision.status is ReferenceImportDecisionStatus.READY
    assert decision.selected is not None
    assert decision.selected.converted_artifact is not None
    assert decision.selected.converted_artifact.artifact_id == "5002"
    assert decision.selected.page_provenance_artifact is not None
    assert decision.selected.page_provenance_artifact.artifact_id == "5003"


@pytest.mark.asyncio
async def test_service_bearer_filters_unbound_newer_page_provenance_before_ranking() -> None:
    """Under SERVICE bearer, a newer unbound main sidecar must not shadow an older bound sidecar."""
    from src.lib.document_sources.import_selection import (
        page_provenance_artifact_for_converted_text,
    )

    main_pdf = _abc_show_all_main_pdf(5001, "WB", display_name="paper_main")
    main_md = _abc_show_all_row(
        5002,
        "WB",
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    bound_older = _page_provenance_row(
        5010,
        "WB",
        file_class="converted_page_provenance_main",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    unbound_newer = _page_provenance_row(
        5099,
        "WB",
        file_class="converted_page_provenance_main",
        display_name="paper_main_merged",
        source=None,
    )
    artifacts = await _list_with_reference([main_pdf, main_md, bound_older, unbound_newer])
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}
    provider = provider_from_fake(FakeABCLiteratureClient())

    selected = page_provenance_artifact_for_converted_text(
        provider=provider,
        source_artifact=by_id["5001"],
        converted_artifact=by_id["5002"],
        artifacts=artifacts,
        bearer_kind=ProviderBearerKind.SERVICE,
        authorized_group_ids=("WB",),
    )

    assert selected is not None
    assert selected.artifact_id == "5010"


@pytest.mark.asyncio
async def test_show_all_page_provenance_requires_explicit_abc_display_name_not_filename_fallback() -> None:
    """Missing ABC display_name must never fall back to filename/name for show_all matching."""
    main_pdf = _abc_show_all_main_pdf(5001, "WB", display_name="paper_main")
    main_md_without_display_name = {
        "referencefile_id": 5002,
        "reference_curie": "AGRKB:101",
        "file_class": "converted_merged_main",
        "file_extension": "md",
        "file_publication_status": "final",
        "filename": "paper_main_merged",
        "source": _abc_source(main_pdf),
        "referencefile_mods": _abc_mod_rows("WB"),
    }
    prov_without_display_name = {
        "referencefile_id": 5003,
        "reference_curie": "AGRKB:101",
        "file_class": "converted_page_provenance_main",
        "file_extension": "json",
        "file_publication_status": "final",
        "filename": "paper_main_merged",
        "source": _abc_source(main_pdf),
        "referencefile_mods": _abc_mod_rows("WB"),
    }
    artifacts = await _list_with_reference(
        [main_pdf, main_md_without_display_name, prov_without_display_name]
    )
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}
    provider = provider_from_fake(FakeABCLiteratureClient())

    assert by_id["5002"].display_name == "paper_main_merged"
    assert by_id["5003"].display_name == "paper_main_merged"
    assert (
        provider.page_provenance_artifact_for_converted_text(
            source_artifact=by_id["5001"],
            converted_artifact=by_id["5002"],
            artifacts=artifacts,
            authorized_group_ids=("WB",),
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
async def test_list_artifacts_classifies_5xx_as_document_source_unavailable(
    status_code: int,
) -> None:
    from agr_ai_curation_alliance.literature.client import ABCLiteratureHTTPError
    from src.lib.document_sources.models import DocumentSourceUnavailable

    fake_client = FakeABCLiteratureClient()

    async def _fail_show(*_args, **_kwargs):
        raise ABCLiteratureHTTPError(
            f"ABC Literature returned HTTP {status_code}",
            status_code=status_code,
            endpoint="/reference/referencefile/show_all/AGRKB:101",
        )

    fake_client.show_referencefiles = _fail_show  # type: ignore[method-assign]
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceUnavailable, match="ABC Literature artifact listing failed"):
        await provider.list_artifacts("AGRKB:101")


@pytest.mark.asyncio
async def test_sidecar_rediscovery_preserves_open_access_reference_for_no_mod_caller() -> None:
    """Open-access SourceReference passed into sidecar rediscovery authorizes a no-MOD caller."""
    from pathlib import Path

    from src.lib.pdf_jobs import upload_execution_service as exec_module

    main_pdf = _abc_show_all_main_pdf(5001, "WB", display_name="paper_main")
    main_md = _abc_show_all_row(
        5002,
        "WB",
        file_class="converted_merged_main",
        file_extension="md",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    main_prov = _page_provenance_row(
        5003,
        "WB",
        file_class="converted_page_provenance_main",
        display_name="paper_main_merged",
        source=_abc_source(main_pdf),
    )
    fake_client = FakeABCLiteratureClient()
    fake_client.show_referencefiles_payload = [main_pdf, main_md, main_prov]  # type: ignore[assignment]
    provider = provider_from_fake(fake_client)

    open_reference = SourceReference(
        provider="abc_literature",
        reference_id="101",
        reference_curie="AGRKB:101",
        open_access=True,
    )
    request = exec_module.ProviderMarkdownExecutionRequest(
        bearer_kind=ProviderBearerKind.CURATOR,
        document_id="doc-oa",
        job_id="job-oa",
        user_id="user-1",
        owner_user_id=42,
        filename="paper.pdf",
        file_path=Path("/tmp/paper.pdf"),
        converted_artifact_id="5002",
        curator_token="curator-token",
        source_provenance={
            "provider": "abc_literature",
            "reference_curie": "AGRKB:101",
            "pdf_artifact_id": "5001",
            "access_scope": "global",
        },
        authorized_group_ids=(),
        source_reference=open_reference,
        page_provenance_artifact_id=None,
        page_provenance_resolved=False,
    )

    _fig_ids, prov_id = await exec_module._sidecar_artifact_ids_for_markdown_request(
        provider=provider,
        request=request,
        request_bearer_token="curator-token",
    )

    assert prov_id == "5003"


def test_abc_registration_declares_supplement_upload_capability() -> None:
    registration = get_document_source_provider_registrations()[0]
    assert registration.capabilities["supplement_upload"] is True


@pytest.mark.asyncio
async def test_upload_supplement_artifact_maps_201_and_errors() -> None:
    from src.lib.document_sources.models import (
        DocumentSourceLoginExpired,
        DocumentSourceUnavailable,
        DocumentSourceUploadRejected,
        SupplementFileCategory,
    )

    fake_client = FakeABCLiteratureClient()
    captured: list[dict[str, Any]] = []

    async def _upload(**kwargs: Any):
        captured.append(kwargs)
        return [
            {
                "referencefile_id": 99001,
                "reference_curie": "AGRKB:101",
                "display_name": "Table_S1",
                "file_class": "supplement",
                "file_extension": "xlsx",
                "file_publication_status": "final",
                "md5sum": "deadbeef" * 4,
                "referencefile_mods": [{"mod_abbreviation": "FB"}],
            }
        ]

    fake_client.upload_supplement_referencefile = _upload  # type: ignore[attr-defined]
    provider = provider_from_fake(fake_client)

    result = await provider.upload_supplement_artifact(
        reference_curie="AGRKB:101",
        filename="Table_S1.xlsx",
        display_name="Table_S1",
        file_extension="xlsx",
        content=b"xlsx-bytes",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        group_id="FB",
        request_bearer_token="curator-jwt",
    )
    assert result.provider == "abc_literature"
    assert result.artifact.artifact_id == "99001"
    assert result.reference_curie == "AGRKB:101"
    assert result.group_id == "FB"
    assert result.will_provider_convert is True
    assert provider.will_convert_uploaded_supplement("xlsx") is True
    assert provider.will_convert_uploaded_supplement("pdf") is True
    assert provider.will_convert_uploaded_supplement("csv") is False
    assert provider.supplement_file_category(result.artifact) is SupplementFileCategory.CONVERTIBLE
    assert captured[0]["mod_abbreviation"] == "FB"
    assert captured[0]["request_bearer_token"] == "curator-jwt"

    async def _upload_with_explicit_nulls(**_kwargs: Any):
        return [
            {
                "referencefile_id": 99002,
                "display_name": None,
                "file_class": "supplement",
                "file_extension": None,
                "file_publication_status": None,
                "referencefile_mods": None,
            }
        ]

    fake_client.upload_supplement_referencefile = _upload_with_explicit_nulls  # type: ignore[attr-defined]
    null_result = await provider.upload_supplement_artifact(
        reference_curie="AGRKB:101",
        filename="Table_S2.xlsx",
        display_name="Table_S2",
        file_extension="xlsx",
        content=b"xlsx-bytes",
        content_type="application/octet-stream",
        group_id="FB",
        request_bearer_token="curator-jwt",
    )
    assert null_result.artifact.artifact_id == "99002"
    assert null_result.artifact.display_name == "Table_S2"
    assert null_result.artifact.metadata["file_class"] == "supplement"
    assert null_result.artifact.metadata["file_extension"] == "xlsx"
    assert null_result.artifact.access_policy.group_ids == ("FB",)
    assert null_result.will_provider_convert is True
    assert provider.supplement_file_category(null_result.artifact) is SupplementFileCategory.CONVERTIBLE

    async def _upload_non_supplement_row(**_kwargs: Any):
        return [{"referencefile_id": 99003, "file_class": "main", "file_extension": "pdf"}]

    fake_client.upload_supplement_referencefile = _upload_non_supplement_row  # type: ignore[attr-defined]
    with pytest.raises(DocumentSourceError, match="no valid supplement file record"):
        await provider.upload_supplement_artifact(
            reference_curie="AGRKB:101",
            filename="Table_S3.pdf",
            display_name="Table_S3",
            file_extension="pdf",
            content=b"%PDF-1.7",
            content_type="application/pdf",
            group_id="FB",
            request_bearer_token="curator-jwt",
        )

    async def _upload_missing_id(**_kwargs: Any):
        return [{"referencefile_id": None, "file_class": "supplement", "file_extension": "xlsx"}]

    fake_client.upload_supplement_referencefile = _upload_missing_id  # type: ignore[attr-defined]
    with pytest.raises(DocumentSourceError, match="no valid supplement file record"):
        await provider.upload_supplement_artifact(
            reference_curie="AGRKB:101",
            filename="Table_S4.xlsx",
            display_name="Table_S4",
            file_extension="xlsx",
            content=b"xlsx-bytes",
            content_type="application/octet-stream",
            group_id="FB",
            request_bearer_token="curator-jwt",
        )

    async def _fail_422(**_kwargs: Any):
        raise ABCLiteratureHTTPError(
            "ABC Literature returned HTTP 422",
            status_code=422,
            endpoint="/reference/referencefile/file_upload/",
        )

    fake_client.upload_supplement_referencefile = _fail_422  # type: ignore[attr-defined]
    with pytest.raises(DocumentSourceUploadRejected) as exc_422:
        await provider.upload_supplement_artifact(
            reference_curie="AGRKB:101",
            filename="Table_S1.xlsx",
            display_name="Table_S1",
            file_extension="xlsx",
            content=b"xlsx-bytes",
            content_type="application/octet-stream",
            group_id="FB",
            request_bearer_token="curator-jwt",
        )
    assert exc_422.value.status_code == 422
    assert exc_422.value.can_retry_local_only is True

    async def _fail_401(**_kwargs: Any):
        raise ABCLiteratureHTTPError(
            "ABC Literature returned HTTP 401",
            status_code=401,
            endpoint="/reference/referencefile/file_upload/",
        )

    fake_client.upload_supplement_referencefile = _fail_401  # type: ignore[attr-defined]
    with pytest.raises(DocumentSourceLoginExpired):
        await provider.upload_supplement_artifact(
            reference_curie="AGRKB:101",
            filename="Table_S1.xlsx",
            display_name="Table_S1",
            file_extension="xlsx",
            content=b"xlsx-bytes",
            content_type="application/octet-stream",
            group_id="FB",
            request_bearer_token="curator-jwt",
        )

    async def _fail_503(**_kwargs: Any):
        raise ABCLiteratureHTTPError(
            "ABC Literature returned HTTP 503",
            status_code=503,
            endpoint="/reference/referencefile/file_upload/",
        )

    fake_client.upload_supplement_referencefile = _fail_503  # type: ignore[attr-defined]
    with pytest.raises(DocumentSourceUnavailable):
        await provider.upload_supplement_artifact(
            reference_curie="AGRKB:101",
            filename="Table_S1.xlsx",
            display_name="Table_S1",
            file_extension="xlsx",
            content=b"xlsx-bytes",
            content_type="application/octet-stream",
            group_id="FB",
            request_bearer_token="curator-jwt",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
@pytest.mark.parametrize(
    ("identifier", "method"),
    [
        ("AGRKB:101", "show_reference"),
        ("PMID:12345", "lookup_external_curie"),
        ("FBrf0123456", "lookup_cross_reference"),
    ],
)
async def test_resolve_reference_classifies_5xx_as_document_source_unavailable(
    status_code: int,
    identifier: str,
    method: str,
) -> None:
    from src.lib.document_sources.models import DocumentSourceUnavailable

    fake_client = FakeABCLiteratureClient()

    async def _fail_lookup(*_args, **_kwargs):
        raise ABCLiteratureHTTPError(
            f"ABC Literature returned HTTP {status_code}",
            status_code=status_code,
            endpoint=f"/reference/{identifier}",
        )

    setattr(fake_client, method, _fail_lookup)
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceUnavailable, match="ABC Literature reference lookup failed"):
        await provider.resolve_reference(identifier)


@pytest.mark.asyncio
async def test_resolve_reference_keeps_4xx_as_generic_document_source_error() -> None:
    from src.lib.document_sources.models import DocumentSourceUnavailable

    fake_client = FakeABCLiteratureClient()

    async def _fail_400(*_args, **_kwargs):
        raise ABCLiteratureHTTPError(
            "ABC Literature returned HTTP 400",
            status_code=400,
            endpoint="/reference/AGRKB:101",
        )

    fake_client.show_reference = _fail_400  # type: ignore[method-assign]
    provider = provider_from_fake(fake_client)

    with pytest.raises(DocumentSourceError, match="ABC Literature reference lookup failed") as caught:
        await provider.resolve_reference("AGRKB:101")
    assert not isinstance(caught.value, DocumentSourceUnavailable)


def test_validate_markdown_accepts_abc_s01_s02_s07_findings_as_warnings(caplog) -> None:
    provider = provider_from_fake(FakeABCLiteratureClient())

    with caplog.at_level("WARNING", logger="agr_ai_curation_alliance.document_sources.abc_literature"):
        warnings = provider.validate_markdown(
            "## Methods\n\nText.\n\n# First title\n\n# Second title\n\n"
            "| allele | source |\n| a1 | paper |\n"
        )

    assert any(message.startswith("S01:") for message in warnings)
    assert any(message.startswith("S02:") for message in warnings)
    assert any(message.startswith("S07:") for message in warnings)
    assert caplog.records
    assert all(getattr(record, "sentry_skip_event", False) for record in caplog.records)


def test_validate_markdown_rejects_blocking_abc_rule_as_validation_error(monkeypatch) -> None:
    import agr_abc_document_parsers
    from types import SimpleNamespace
    from src.lib.document_sources.models import (
        DocumentSourceIngestionError,
        DocumentSourceMarkdownValidationError,
    )

    unknown_issue = SimpleNamespace(
        rule_id="S99",
        line=12,
        message="Unsafe future structural condition",
    )
    monkeypatch.setattr(
        agr_abc_document_parsers,
        "validate_markdown",
        lambda _markdown: SimpleNamespace(errors=[unknown_issue], warnings=[]),
    )
    provider = provider_from_fake(FakeABCLiteratureClient())

    with pytest.raises(
        DocumentSourceMarkdownValidationError,
        match="S99: line 12: Unsafe future structural condition",
    ) as caught:
        provider.validate_markdown("# Title\n")
    assert isinstance(caught.value, DocumentSourceIngestionError)


def test_validate_markdown_missing_package_raises_validator_unavailable(monkeypatch) -> None:
    import builtins
    from src.lib.document_sources.models import (
        DocumentSourceIngestionError,
        DocumentSourceMarkdownValidationError,
        DocumentSourceMarkdownValidatorUnavailable,
    )

    real_import = builtins.__import__

    def _missing_parser(name, *args, **kwargs):
        if name == "agr_abc_document_parsers":
            raise ModuleNotFoundError("No module named 'agr_abc_document_parsers'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _missing_parser)
    provider = provider_from_fake(FakeABCLiteratureClient())

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as caught:
        provider.validate_markdown("# Title\n")

    assert not isinstance(caught.value, DocumentSourceMarkdownValidationError)
    assert not isinstance(caught.value, DocumentSourceIngestionError)
    assert "ModuleNotFoundError" in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_validate_markdown_runtime_crash_raises_chain_free_validator_unavailable(monkeypatch) -> None:
    import agr_abc_document_parsers
    from src.lib.document_sources.models import (
        DocumentSourceIngestionError,
        DocumentSourceMarkdownValidationError,
        DocumentSourceMarkdownValidatorUnavailable,
    )

    monkeypatch.setattr(
        agr_abc_document_parsers,
        "validate_markdown",
        lambda _markdown: (_ for _ in ()).throw(
            RuntimeError("raw unpublished manuscript text")
        ),
    )
    provider = provider_from_fake(FakeABCLiteratureClient())

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as caught:
        provider.validate_markdown("# Title\n")

    assert not isinstance(caught.value, DocumentSourceMarkdownValidationError)
    assert not isinstance(caught.value, DocumentSourceIngestionError)
    assert "RuntimeError" in str(caught.value)
    assert "raw unpublished manuscript text" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "malformed_factory",
    [
        lambda: None,
        lambda: __import__("types").SimpleNamespace(errors=None, warnings=[]),
        lambda: __import__("types").SimpleNamespace(errors=[], warnings=None),
        lambda: __import__("types").SimpleNamespace(errors="bad", warnings=[]),
        lambda: __import__("types").SimpleNamespace(errors=[None], warnings=[]),
        lambda: __import__("types").SimpleNamespace(errors=[], warnings=[None]),
    ],
)
def test_validate_markdown_malformed_parser_result_raises_validator_unavailable(
    monkeypatch,
    malformed_factory,
) -> None:
    import agr_abc_document_parsers
    from src.lib.document_sources.models import (
        DocumentSourceIngestionError,
        DocumentSourceMarkdownValidationError,
        DocumentSourceMarkdownValidatorUnavailable,
    )

    monkeypatch.setattr(
        agr_abc_document_parsers,
        "validate_markdown",
        lambda _markdown: malformed_factory(),
    )
    provider = provider_from_fake(FakeABCLiteratureClient())

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as caught:
        provider.validate_markdown("# Title\n")

    assert not isinstance(caught.value, DocumentSourceMarkdownValidationError)
    assert not isinstance(caught.value, DocumentSourceIngestionError)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None

@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reason", "would_start"), [
    ("failed", "worker_exited", True),
    ("failed", "conversion_failed", False),
    ("not_converted", None, True),
    ("no_sources", None, False),
    ("converted", None, False),
    ("running", None, False),
])
async def test_read_only_conversion_status_preserves_provider_detail(status, reason, would_start):
    client = FakeABCLiteratureClient()
    progress = {
        "source": {"referencefile_id": 10},
        "status": "pending",
        "converted": {"display_name": "paper_merged", "file_class": "converted_merged_main"},
    }
    client.conversion_payload = {
        "status": status, "failure_reason": reason, "would_start": would_start,
        "error_message": "ABC worker exited" if reason else None, "per_file_progress": [progress],
    }
    answer = await provider_from_fake(client).check_conversion_status("AGRKB:101", request_bearer_token="reader")
    assert client.calls == [("request_referencefile_conversion", {
        "reference": "AGRKB:101", "wait": False, "dry_run": True, "request_bearer_token": "reader",
    })]
    assert answer.status is SourceConversionStatus(status)
    assert answer.metadata["failure_reason"] == reason
    assert answer.metadata["would_start"] is would_start
    assert answer.error_message == client.conversion_payload["error_message"]
    assert answer.per_file_progress == (progress,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_file_size", "expected_size_bytes"),
    [
        (2_516_582, 2_516_582),
        (0, 0),
        (None, None),
        (True, None),
        (False, None),
        (-1, None),
        ("1024", None),
        (1024.5, None),
    ],
)
async def test_list_artifacts_maps_abc_file_size_strictly(
    raw_file_size: Any,
    expected_size_bytes: int | None,
) -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = _abc_reference_record()
    row = _abc_show_all_row(
        20,
        "WB",
        file_class="supplement",
        file_extension="xlsx",
        display_name="Table_S1",
    )
    row["file_size"] = raw_file_size
    omitted_row = _abc_show_all_row(
        21,
        "WB",
        file_class="supplement",
        file_extension="pdf",
        display_name="Supp_PDF",
    )
    omitted_row.pop("file_size", None)
    client.show_referencefiles_payload = [row, omitted_row]  # type: ignore[assignment]

    provider = provider_from_fake(client)
    reference = await provider.resolve_reference("AGRKB:101", request_bearer_token="curator-token")
    artifacts = {
        artifact.artifact_id: artifact
        for artifact in await provider.list_artifacts(reference, request_bearer_token="curator-token")
    }

    assert artifacts["20"].size_bytes == expected_size_bytes
    assert artifacts["21"].size_bytes is None
    assert not any(name == "download_referencefile" for name, _ in client.calls)


@pytest.mark.asyncio
async def test_find_artifacts_by_checksum_and_upload_preserve_abc_file_size_without_fallback() -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=True,
        copyright_license_name="CC BY 4.0",
    )
    client.by_md5_payload = [
        {
            "referencefile_id": 501,
            "reference_id": 101,
            "reference_curie": "AGRKB:101",
            "file_class": "main",
            "file_extension": "pdf",
            "display_name": "Paper.pdf",
            "md5sum": "abc123",
            "file_publication_status": "final",
            "open_access": True,
            "file_size": 4_194_304,
            "referencefile_mods": [{"mod_abbreviation": "WB"}],
            "converted_referencefiles": [
                {
                    "referencefile_id": 502,
                    "file_class": "converted_merged_main",
                    "file_extension": "md",
                    "display_name": "Paper_merged",
                    "file_size": 12_345,
                }
            ],
        }
    ]
    provider = provider_from_fake(client)
    matched = {
        artifact.artifact_id: artifact
        for artifact in await provider.find_artifacts_by_checksum(
            "abc123",
            request_bearer_token="curator-token",
        )
    }
    assert matched["501"].size_bytes == 4_194_304
    assert matched["502"].size_bytes == 12_345

    async def _upload(**_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "referencefile_id": 601,
                "file_class": "supplement",
                "file_extension": "xlsx",
                "display_name": "Uploaded_S1",
                "file_publication_status": "final",
                "referencefile_mods": [{"mod_abbreviation": "WB"}],
            }
        ]

    client.upload_supplement_referencefile = _upload  # type: ignore[attr-defined]
    uploaded = await provider.upload_supplement_artifact(
        reference_curie="AGRKB:101",
        filename="Uploaded_S1.xlsx",
        display_name="Uploaded_S1",
        file_extension="xlsx",
        content=b"raw-workbook-bytes",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        group_id="WB",
        request_bearer_token="curator-token",
    )
    # No local len(content) fallback when ABC omits file_size.
    assert uploaded.artifact.size_bytes is None


# --- KANBAN-2343: MOD corpus warning on ABC reference resolution ---


@pytest.mark.asyncio
async def test_abc_resolve_reference_inside_curator_mod_corpus_emits_no_warning() -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "Zebrafish paper",
        "mod_corpus_associations": [
            {"mod_abbreviation": "ZFIN", "corpus": True, "mod_corpus_sort_source": "manual_creation"},
            {"mod_abbreviation": "FB", "corpus": False},
        ],
    }
    client.show_referencefiles_payload = {
        "referencefiles": [
            {
                "referencefile_id": 500,
                "reference_id": 101,
                "display_name": "paper.pdf",
                "file_class": "main",
                "file_extension": "pdf",
                "file_publication_status": "final",
                "pdf_type": "pdf",
                "referencefile_mods": [{"mod_abbreviation": "ZFIN"}],
            }
        ]
    }
    provider = provider_from_fake(client)

    decision = await select_reference_import_candidate(
        provider=provider,
        identifier="AGRKB:101",
        authorized_group_ids=("ZFIN",),
        bearer_kind=ProviderBearerKind.CURATOR,
        request_bearer_token="curator-token",
        allow_conversion_request=False,
    )

    assert decision.is_ready
    assert decision.scope_warning is None
    # Zero extra HTTP calls beyond show_reference + show_referencefiles.
    assert [name for name, _ in client.calls] == ["show_reference", "show_referencefiles"]


@pytest.mark.asyncio
async def test_abc_resolve_reference_explicitly_outside_curator_mod_corpus_warns() -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "FlyBase paper",
        "mod_corpus_associations": [
            {"mod_abbreviation": "ZFIN", "corpus": False},
            {"mod_abbreviation": "FB", "corpus": True},
        ],
    }
    client.show_referencefiles_payload = {
        "referencefiles": [
            {
                "referencefile_id": 500,
                "reference_id": 101,
                "display_name": "paper.pdf",
                "file_class": "main",
                "file_extension": "pdf",
                "file_publication_status": "final",
                "pdf_type": "pdf",
                "open_access": True,
                "referencefile_mods": [{"mod_abbreviation": None}],
            }
        ]
    }
    provider = provider_from_fake(client)

    decision = await select_reference_import_candidate(
        provider=provider,
        identifier="AGRKB:101",
        authorized_group_ids=("ZFIN",),
        bearer_kind=ProviderBearerKind.CURATOR,
        request_bearer_token="curator-token",
        allow_conversion_request=False,
    )

    assert decision.is_ready
    assert decision.scope_warning is not None
    assert decision.scope_warning.code == "outside_corpus"
    assert decision.scope_warning.label == "Outside ZFIN corpus"
    assert decision.scope_warning.member_groups == ("FB",)
    assert decision.scope_warning.message == (
        "This reference is marked outside the ZFIN corpus (currently in: FB). "
        "Saving topic tags in ABC will move it into the ZFIN corpus."
    )
    assert [name for name, _ in client.calls] == ["show_reference", "show_referencefiles"]


@pytest.mark.asyncio
async def test_abc_resolve_reference_unreviewed_corpus_state_warns() -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "Unreviewed paper",
        "mod_corpus_associations": [
            {"mod_abbreviation": "ZFIN", "corpus": None},
            {"mod_abbreviation": "FB", "corpus": True},
            {"mod_abbreviation": "SGD", "corpus": True},
        ],
    }
    provider = provider_from_fake(client)
    reference = await provider.resolve_reference("AGRKB:101", request_bearer_token="curator-token")

    warning = provider.reference_scope_warning(reference, authorized_group_ids=("zfin",))

    assert warning is not None
    assert warning.code == "unconfirmed_corpus"
    assert warning.label == "Not confirmed in ZFIN corpus"
    assert warning.member_groups == ("FB", "SGD")
    assert warning.message == (
        "This reference is not yet confirmed in the ZFIN corpus (currently in: FB, SGD). "
        "Saving topic tags in ABC will add it to the ZFIN corpus."
    )


@pytest.mark.asyncio
async def test_abc_resolve_reference_other_mod_only_or_empty_associations_warns() -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = {
        "reference_id": 101,
        "curie": "AGRKB:101",
        "title": "Other MOD paper",
        "mod_corpus_associations": [
            {"mod_abbreviation": "FB", "corpus": True},
        ],
    }
    provider = provider_from_fake(client)
    reference = await provider.resolve_reference("AGRKB:101", request_bearer_token="curator-token")

    warning = provider.reference_scope_warning(reference, authorized_group_ids=("ZFIN",))
    assert warning is not None
    assert warning.code == "not_in_corpus"
    assert warning.label == "Not in ZFIN corpus"
    assert warning.member_groups == ("FB",)
    assert warning.message == (
        "This reference is not in the ZFIN corpus (currently in: FB). "
        "Saving topic tags in ABC will add it to the ZFIN corpus."
    )

    # Empty mod_corpus_associations omits "(currently in: ...)".
    client.show_reference_payload = {
        "reference_id": 102,
        "curie": "AGRKB:102",
        "title": "Unassigned paper",
        "mod_corpus_associations": [],
    }
    empty_ref = await provider.resolve_reference("AGRKB:102", request_bearer_token="curator-token")
    empty_warning = provider.reference_scope_warning(empty_ref, authorized_group_ids=("ZFIN",))
    assert empty_warning is not None
    assert empty_warning.code == "not_in_corpus"
    assert empty_warning.member_groups == ()
    assert empty_warning.message == (
        "This reference is not in the ZFIN corpus. "
        "Saving topic tags in ABC will add it to the ZFIN corpus."
    )


@pytest.mark.asyncio
async def test_abc_resolve_reference_multi_mod_curator_corpus_warning_cases() -> None:
    client = FakeABCLiteratureClient()
    provider = provider_from_fake(client)

    # Multi-MOD curator where 1 of 2 MODs is inside corpus -> no warning.
    client.show_reference_payload = {
        "reference_id": 201,
        "curie": "AGRKB:201",
        "mod_corpus_associations": [
            {"mod_abbreviation": "FB", "corpus": True},
            {"mod_abbreviation": "ZFIN", "corpus": False},
        ],
    }
    ref_one_inside = await provider.resolve_reference("AGRKB:201", request_bearer_token="curator-token")
    assert provider.reference_scope_warning(ref_one_inside, authorized_group_ids=("ZFIN", "FB")) is None

    # Multi-MOD curator where 0 of 2 MODs are inside (both explicitly outside) -> warns.
    client.show_reference_payload = {
        "reference_id": 202,
        "curie": "AGRKB:202",
        "mod_corpus_associations": [
            {"mod_abbreviation": "FB", "corpus": False},
            {"mod_abbreviation": "ZFIN", "corpus": False},
            {"mod_abbreviation": "SGD", "corpus": True},
        ],
    }
    ref_all_outside = await provider.resolve_reference("AGRKB:202", request_bearer_token="curator-token")
    warning_all_outside = provider.reference_scope_warning(
        ref_all_outside,
        authorized_group_ids=("ZFIN", "FB"),
    )
    assert warning_all_outside is not None
    assert warning_all_outside.code == "outside_corpus"
    assert warning_all_outside.label == "Outside your MOD corpus"
    assert warning_all_outside.member_groups == ("SGD",)
    assert "FB and ZFIN corpora (currently in: SGD)" in warning_all_outside.message

    # Multi-MOD curator with mixed outside + absent -> warns with single parenthetical detail.
    client.show_reference_payload = {
        "reference_id": 203,
        "curie": "AGRKB:203",
        "mod_corpus_associations": [
            {"mod_abbreviation": "FB", "corpus": False},
            {"mod_abbreviation": "WB", "corpus": True},
        ],
    }
    ref_mixed = await provider.resolve_reference("AGRKB:203", request_bearer_token="curator-token")
    warning_mixed = provider.reference_scope_warning(
        ref_mixed,
        authorized_group_ids=("ZFIN", "FB"),
    )
    assert warning_mixed is not None
    assert warning_mixed.code == "outside_corpus"
    assert warning_mixed.member_groups == ("WB",)
    assert "(marked outside: FB; currently in: WB)" in warning_mixed.message

    # Multi-MOD curator where neither MOD is associated -> warns.
    client.show_reference_payload = {
        "reference_id": 204,
        "curie": "AGRKB:204",
        "mod_corpus_associations": [
            {"mod_abbreviation": "XB", "corpus": True},
        ],
    }
    ref_none_associated = await provider.resolve_reference("AGRKB:204", request_bearer_token="curator-token")
    warning_none = provider.reference_scope_warning(
        ref_none_associated,
        authorized_group_ids=("ZFIN", "FB"),
    )
    assert warning_none is not None
    assert warning_none.code == "not_in_corpus"
    assert warning_none.label == "Not in your MOD corpus"
    assert warning_none.member_groups == ("XB",)
    assert "FB or ZFIN corpus (currently in: XB)" in warning_none.message


@pytest.mark.asyncio
async def test_abc_resolve_reference_ungrouped_or_non_mod_user_emits_no_warning() -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = {
        "reference_id": 301,
        "curie": "AGRKB:301",
        "mod_corpus_associations": [
            {"mod_abbreviation": "FB", "corpus": True},
        ],
    }
    provider = provider_from_fake(client)
    reference = await provider.resolve_reference("AGRKB:301", request_bearer_token="curator-token")

    assert provider.reference_scope_warning(reference, authorized_group_ids=()) is None
    assert provider.reference_scope_warning(reference, authorized_group_ids=("ADMIN", "GUEST")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_payload",
    [
        {"reference_id": 401, "curie": "AGRKB:401"},
        {"reference_id": 402, "curie": "AGRKB:402", "mod_corpus_associations": None},
        {"reference_id": 403, "curie": "AGRKB:403", "mod_corpus_associations": "ZFIN"},
        {"reference_id": 404, "curie": "AGRKB:404", "mod_corpus_associations": 123},
        {"reference_id": 405, "curie": "AGRKB:405", "mod_corpus_associations": {"ZFIN": True}},
        {
            "reference_id": 406,
            "curie": "AGRKB:406",
            "mod_corpus_associations": ["bad", 123, {"mod_abbreviation": 99, "corpus": True}],
        },
    ],
)
async def test_abc_resolve_reference_missing_or_malformed_corpus_associations_never_crashes_or_false_warns(
    raw_payload: dict[str, Any],
) -> None:
    client = FakeABCLiteratureClient()
    client.show_reference_payload = raw_payload
    provider = provider_from_fake(client)

    reference = await provider.resolve_reference(
        raw_payload["curie"],
        request_bearer_token="curator-token",
    )

    assert provider.reference_scope_warning(reference, authorized_group_ids=("ZFIN",)) is None


@pytest.mark.asyncio
async def test_abc_resolve_reference_corpus_parser_rejects_malformed_and_skips_non_canonical_mods() -> None:
    client = FakeABCLiteratureClient()
    provider = provider_from_fake(client)

    # Structurally malformed entries (non-mapping, blank/non-string MOD, missing corpus,
    # non-bool/non-null corpus) invalidate the whole payload even alongside a valid row.
    for ref_id, associations in (
        (410, [{"mod_abbreviation": "ZFIN", "corpus": "true"}]),
        (411, [{"mod_abbreviation": "ZFIN", "corpus": 1}]),
        (412, [{"mod_abbreviation": "ZFIN", "corpus": []}]),
        (413, [{"mod_abbreviation": "ZFIN"}]),
        (414, [{"mod_abbreviation": "   ", "corpus": True}]),
        (415, [{"mod_abbreviation": "ZFIN", "corpus": "true"}, {"mod_abbreviation": "FB", "corpus": True}]),
        (416, ["bad-entry", {"mod_abbreviation": "FB", "corpus": True}]),
    ):
        client.show_reference_payload = {
            "reference_id": ref_id,
            "curie": f"AGRKB:{ref_id}",
            "mod_corpus_associations": associations,
        }
        ref = await provider.resolve_reference(f"AGRKB:{ref_id}", request_bearer_token="curator-token")
        assert provider.reference_scope_warning(ref, authorized_group_ids=("ZFIN",)) is None

    # Well-formed non-canonical MOD entries (e.g. Alliance-level "AGR" or arbitrary label)
    # are skipped cleanly without leaking into member_groups or warning copy.
    client.show_reference_payload = {
        "reference_id": 417,
        "curie": "AGRKB:417",
        "mod_corpus_associations": [
            {"mod_abbreviation": "AGR", "corpus": True},
        ],
    }
    ref_non_canonical_only = await provider.resolve_reference(
        "AGRKB:417", request_bearer_token="curator-token"
    )
    warning_non_canonical_only = provider.reference_scope_warning(
        ref_non_canonical_only, authorized_group_ids=("ZFIN",)
    )
    assert warning_non_canonical_only is not None
    assert warning_non_canonical_only.code == "not_in_corpus"
    assert warning_non_canonical_only.member_groups == ()
    assert "AGR" not in warning_non_canonical_only.message

    client.show_reference_payload = {
        "reference_id": 418,
        "curie": "AGRKB:418",
        "mod_corpus_associations": [
            {"mod_abbreviation": "curator@example.org", "corpus": True},
            {"mod_abbreviation": "AGR", "corpus": True},
            {"mod_abbreviation": "FB", "corpus": True},
        ],
    }
    ref_mixed_mods = await provider.resolve_reference("AGRKB:418", request_bearer_token="curator-token")
    warning_mixed = provider.reference_scope_warning(ref_mixed_mods, authorized_group_ids=("ZFIN",))
    assert warning_mixed is not None
    assert warning_mixed.code == "not_in_corpus"
    assert warning_mixed.member_groups == ("FB",)
    assert "curator@example.org" not in warning_mixed.message
    assert "AGR" not in warning_mixed.message

    # Duplicate entries for the same MOD prefer corpus=True.
    client.show_reference_payload = {
        "reference_id": 419,
        "curie": "AGRKB:419",
        "mod_corpus_associations": [
            {"mod_abbreviation": "ZFIN", "corpus": False},
            {"mod_abbreviation": "ZFIN", "corpus": True},
        ],
    }
    ref_duplicate = await provider.resolve_reference("AGRKB:419", request_bearer_token="curator-token")
    assert provider.reference_scope_warning(ref_duplicate, authorized_group_ids=("ZFIN",)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["FBrf0123456", "ZDB-PUB-200229-13"])
async def test_abc_resolve_reference_cross_reference_path_evaluates_corpus_warning(
    identifier: str,
) -> None:
    client = FakeABCLiteratureClient()
    client.cross_reference_payload = {
        "reference_id": 501,
        "curie": "AGRKB:501",
        "title": "Cross-reference resolved paper",
        "mod_corpus_associations": [
            {"mod_abbreviation": "FB", "corpus": True},
        ],
    }
    provider = provider_from_fake(client)

    reference = await provider.resolve_reference(identifier, request_bearer_token="curator-token")
    warning = provider.reference_scope_warning(reference, authorized_group_ids=("ZFIN",))

    assert warning is not None
    assert warning.code == "not_in_corpus"
    assert warning.label == "Not in ZFIN corpus"
    assert warning.member_groups == ("FB",)
    assert [name for name, _ in client.calls] == ["lookup_cross_reference"]
