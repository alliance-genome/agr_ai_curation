"""Decode frozen paper bytes for the existing document ingestion pipeline.

This module handles document content only. Authentication, document identity,
and execution messages must be supplied separately by the worker, never read
from paper JSON or markup.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal, Sequence
from uuid import UUID

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from .models import BenchmarkFileMetadataText, FrozenStrictModel


BUNDLE_MEDIA_TYPE = "application/vnd.benchmark.document-bundle+json"
DocumentMediaType = Literal["application/json", "application/xml", "text/plain", "text/markdown"]


class BundleFileSelection(FrozenStrictModel):
    file_id: BenchmarkFileMetadataText
    file_name: BenchmarkFileMetadataText = Field(max_length=255)
    role: Literal["main", "supplement"]
    single_title_required: bool = False

    @field_validator("file_name")
    @classmethod
    def require_nonblank_file_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Bundle file name must contain a non-whitespace character")
        return value


def validate_bundle_order(files: Sequence[BundleFileSelection]) -> None:
    if not files or files[0].role != "main" or any(f.role != "supplement" for f in files[1:]):
        raise PydanticCustomError(
            "invalid_bundle_order", "Bundle requires one leading main file followed by ordered supplements",
        )
    if len({f.file_id for f in files}) != len(files):
        raise PydanticCustomError("duplicate_file_id", "Bundle file IDs must be unique")


class SnapshotBundleMember(BundleFileSelection):
    snapshot_id: UUID


class SnapshotBundleSelection(FrozenStrictModel):
    files: tuple[SnapshotBundleMember, ...] = Field(min_length=1, strict=False)

    @model_validator(mode="after")
    def validate_files(self):
        validate_bundle_order(self.files)
        return self


class BundleFileMetadata(BundleFileSelection):
    checksum: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    content_type: DocumentMediaType
    text_preparation_version: BenchmarkFileMetadataText


class FrozenBundleFile(BundleFileMetadata):
    content: str

    @model_validator(mode="after")
    def verify_checksum(self):
        if self.checksum != "sha256:" + hashlib.sha256(self.content.encode()).hexdigest():
            raise PydanticCustomError("checksum_mismatch", "Bundle file checksum mismatch")
        return self


class FrozenDocumentBundle(FrozenStrictModel):
    files: tuple[FrozenBundleFile, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_files(self):
        validate_bundle_order(self.files)
        return self


class BenchmarkDocumentError(ValueError):
    """Public structural refusal. Details contain a fixed code and an optional file ordinal."""

    def __init__(self, code: str, file_index: int | None = None):
        self.code = code
        self.file_index = file_index
        super().__init__(code if file_index is None else f"File {file_index}: {code}")


def parse_frozen_bundle(content: bytes) -> FrozenDocumentBundle:
    try:
        return FrozenDocumentBundle.model_validate_json(content)
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_input=False)[0]
        code = error["type"]
        location = error["loc"]
        index = location[1] if len(location) > 1 and isinstance(location[1], int) else None
        if code not in {"invalid_bundle_order", "duplicate_file_id", "checksum_mismatch"}:
            code = "invalid_bundle_manifest"
    raise BenchmarkDocumentError(code, index)


def validate_frozen_document(content: bytes, *, content_type: str) -> None:
    if content_type == BUNDLE_MEDIA_TYPE:
        parse_frozen_bundle(content)
    else:
        decode_frozen_document(content, content_type=content_type)


def decode_frozen_document(content: bytes, *, content_type: str) -> list[dict[str, Any]]:
    """Normalize supported extracted formats without source or network reads.

    Local snapshots already contain pipeline elements. Markdown and XML use
    the application's installed document parsers, retaining scientific section,
    table, and figure structure rather than flattening the paper into a prompt.
    """

    text = content.decode("utf-8")
    if content_type == "application/json":
        elements = json.loads(text)
    elif content_type in {"text/plain", "text/markdown", "application/xml"}:
        from src.lib.document_sources.ingestion import _strip_markdown_image_assets
        from src.lib.pipeline.pdfx_parser import markdown_to_pipeline_elements

        if content_type == "application/xml":
            from agr_abc_document_parsers import convert_xml_to_markdown

            # The installed parser supports JATS/TEI and disables network,
            # DTD loading, and entity resolution. Do not dereference XML URLs.
            text = convert_xml_to_markdown(content)
        elements = markdown_to_pipeline_elements(_strip_markdown_image_assets(text))
    else:
        raise ValueError("Unsupported frozen benchmark document content type")

    if not isinstance(elements, list) or not elements:
        raise ValueError("Frozen benchmark document must contain extracted elements")
    for element in elements:
        if (
            not isinstance(element, dict)
            or not isinstance(element.get("text"), str)
            or not isinstance(element.get("metadata", {}), dict)
        ):
            raise ValueError("Frozen benchmark document contains an invalid extracted element")
    if not any(element["text"].strip() for element in elements):
        raise ValueError("Frozen benchmark document contains no readable text")
    return elements
