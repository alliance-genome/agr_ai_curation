import type {
  DocumentReferenceLinkSummary,
  DocumentSourceProvenance,
  DocumentSourceProviderConfiguration,
  DocumentSourceProviderMetadata,
} from '../services/weaviate';

export const documentSourceProviderLabel = (
  source?: DocumentSourceProvenance | null
): string => {
  if (!source?.provider) {
    return 'Uploaded PDF';
  }
  return source.providerMetadata?.displayLabel || source.provider;
};

export const resolveProviderShortLabelFromMetadata = (
  presentation?: DocumentSourceProviderMetadata | null,
): string | null => {
  const shortLabel = presentation?.shortLabel?.trim();
  if (shortLabel) {
    return shortLabel;
  }
  const displayLabel = presentation?.displayLabel?.trim();
  return displayLabel || null;
};

export const resolveLinkedProviderBadgeLabel = (
  referenceLink: DocumentReferenceLinkSummary,
  providerConfig?: DocumentSourceProviderConfiguration | null,
): string => {
  if (providerConfig && providerConfig.provider === referenceLink.provider) {
    const shortLabel = resolveProviderShortLabelFromMetadata(providerConfig.presentation);
    if (shortLabel) {
      return `Linked to ${shortLabel}`;
    }
  }
  return 'Linked';
};

export const formatExternalIdsText = (
  externalIds?: Record<string, string | string[]> | null,
): string | null => {
  if (!externalIds) {
    return null;
  }
  const entries = Object.entries(externalIds)
    .map(([key, value]) => {
      const formattedValue = Array.isArray(value)
        ? value.filter(Boolean).join(', ')
        : value;
      return formattedValue ? `${key.toUpperCase()}: ${formattedValue}` : null;
    })
    .filter((entry): entry is string => Boolean(entry));
  return entries.length > 0 ? entries.join(' · ') : null;
};

const externalIdentifierLabel = (
  externalIds: Record<string, string | string[]> | null | undefined,
  requestedKey?: string
): string | null => {
  if (!externalIds) {
    return null;
  }

  const entry = requestedKey
    ? Object.entries(externalIds).find(
        ([candidate]) => candidate.toLowerCase() === requestedKey.toLowerCase()
      )
    : Object.entries(externalIds)[0];
  if (!entry) {
    return null;
  }

  const [label, rawValue] = entry;
  const value = Array.isArray(rawValue) ? rawValue[0] : rawValue;
  return value ? `${label.toUpperCase()}: ${value}` : null;
};

export const documentReferenceLinkLabel = (
  link: DocumentReferenceLinkSummary,
): string => {
  const pmid = externalIdentifierLabel(link.externalIds, 'pmid');
  if (pmid && pmid !== link.referenceCurie) {
    return `${pmid} · ${link.referenceCurie}`;
  }
  return link.referenceCurie;
};

const configuredReferenceLabel = (
  source: DocumentSourceProvenance,
  selector: string
): string | null => {
  if (selector.startsWith('external_ids.')) {
    return externalIdentifierLabel(source.externalIds, selector.slice('external_ids.'.length));
  }

  const fields: Record<string, string | null | undefined> = {
    reference_curie: source.referenceCurie,
    reference_id: source.referenceId,
    source_md5: source.sourceMd5,
  };
  return fields[selector] || null;
};

export const documentSourceReferenceLabel = (
  source?: DocumentSourceProvenance | null
): string => {
  if (!source) {
    return 'Uploaded PDF';
  }

  const priority = source.providerMetadata?.referenceLabelPriority;
  if (!priority?.length) {
    return 'Provider presentation metadata missing';
  }

  for (const selector of priority) {
    const label = configuredReferenceLabel(source, selector);
    if (label) {
      return label;
    }
  }

  return 'Provider reference unavailable';
};
