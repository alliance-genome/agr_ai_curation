import { describe, expect, it } from 'vitest';

import {
  applyBatchLimitToReferences,
  buildAddLiteratureReferenceUrl,
  formatBatchLimitWarning,
  parseReferenceQueryParams,
} from './referenceDeepLinks';

describe('referenceDeepLinks', () => {
  it('parses single, repeated, and comma-separated reference params while trimming and deduplicating in order', () => {
    expect(parseReferenceQueryParams('?reference=AGRKB:101000001310396')).toEqual([
      'AGRKB:101000001310396',
    ]);

    expect(
      parseReferenceQueryParams('?reference=AGRKB:1&reference=PMID:2&reference=agrkb:1'),
    ).toEqual(['AGRKB:1', 'PMID:2']);

    expect(
      parseReferenceQueryParams('?reference= AGRKB:1 , AGRKB:2 , &reference=AGRKB:2,PMID:3'),
    ).toEqual(['AGRKB:1', 'AGRKB:2', 'PMID:3']);

    expect(parseReferenceQueryParams('?reference=%20%20,%20')).toEqual([]);
    expect(parseReferenceQueryParams('')).toEqual([]);
  });

  it('builds clean Add Literature URLs with repeated reference query parameters', () => {
    expect(buildAddLiteratureReferenceUrl([])).toBe('/weaviate/add-literature');
    expect(buildAddLiteratureReferenceUrl(['AGRKB:1', 'PMID:2'])).toBe(
      '/weaviate/add-literature?reference=AGRKB%3A1&reference=PMID%3A2',
    );
  });

  it('enforces the configured batch limit and formats a clear omission warning', () => {
    const ids = ['AGRKB:1', 'AGRKB:2', 'AGRKB:3', 'AGRKB:4'];
    const limited = applyBatchLimitToReferences(ids, 2);
    expect(limited).toEqual({
      included: ['AGRKB:1', 'AGRKB:2'],
      omitted: ['AGRKB:3', 'AGRKB:4'],
      exceeded: true,
    });

    expect(formatBatchLimitWarning(4, 2, limited.omitted)).toContain('exceeds the batch limit of 2');
    expect(formatBatchLimitWarning(4, 2, limited.omitted)).toContain('AGRKB:3, AGRKB:4');

    expect(applyBatchLimitToReferences(ids, null)).toEqual({
      included: ids,
      omitted: [],
      exceeded: false,
    });
  });
});
