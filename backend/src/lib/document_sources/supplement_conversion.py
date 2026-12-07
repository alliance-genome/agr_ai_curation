"""Revalidate a curator's selection and request conversion for a ready paper."""

from __future__ import annotations

from dataclasses import replace

from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.file_assessment import normalize_md5
from src.lib.document_sources.file_listing import FileListing, ListedFileStatus, report_download_outage
from src.lib.document_sources.file_reasons import FileReason
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceProvider,
    ProviderBearerKind,
    SourceConversionResult,
    SourceReference,
)
from src.lib.document_sources.supplement_plan import ChosenSupplement


def reconcile_waiting_choices(
    chosen: tuple[ChosenSupplement, ...], listing: FileListing,
) -> tuple[tuple[ChosenSupplement, ...], dict[str, FileReason]]:
    """Check originally unconverted choices against the caller's current listing.

    A file that became ready can go straight to the add with its new checksum.
    Already-converted choices retain the checksum the curator actually selected.
    """
    by_id = {row.provider_file_id: row for row in listing.files}
    choices = []
    refused = {}
    for item in chosen:
        row = by_id.get(item.provider_file_id)
        if row is not None:
            item = replace(item, display_name=row.display_name)
        if item.converted_md5 is None:
            if row is None:
                refused[item.provider_file_id] = FileReason.FILE_NOT_IN_REFERENCE
            elif row.in_this_paper:
                refused[item.provider_file_id] = FileReason.ALREADY_IN_PAPER
            elif not row.tickable or row.category is None:
                refused[item.provider_file_id] = FileReason.FILE_NOT_TICKABLE
            elif normalize_md5(item.md5) != row.md5:
                refused[item.provider_file_id] = FileReason.FILE_CHANGED_SINCE_LISTED
            elif row.status is ListedFileStatus.READY:
                item = replace(item, converted_md5=row.converted_md5)
        choices.append(item)
    return tuple(choices), refused


async def request_supplement_conversion(
    provider: DocumentSourceProvider, reference: SourceReference, context: DocumentSourceRequestContext,
) -> tuple[SourceConversionResult | None, FileReason | None]:
    """Return the conversion answer or the provider's refusal. A refused login ends further provider work."""
    if context.bearer_kind is not ProviderBearerKind.CURATOR or not context.curator_token:
        raise ValueError("Supplement conversion requires a curator login")
    try:
        answer = await provider.request_conversion(
            reference, wait=False, request_bearer_token=context.curator_token,
        )
    except DocumentSourceLoginExpired:
        raise  # This bearer cannot be used for any further provider work.
    except DocumentSourceAccessDenied:
        return None, FileReason.ACCESS_DENIED
    except DocumentSourceError:
        report_download_outage(
            component="document_sources", operation="supplement_conversion_request_failed",
            message="Document source unavailable during supplement conversion request", counts={},
        )
        return None, FileReason.SOURCE_UNAVAILABLE
    return answer, None
