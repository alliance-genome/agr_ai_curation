import { describe, expect, it } from 'vitest'

import {
  buildNormalizedTextSourceMap,
  extractSentenceCandidate,
  flattenSuperscriptBrackets,
  normalizeTextForEvidenceMatch,
  sanitizeEvidenceSearchText,
  splitNormalizedWords,
} from './textNormalization'
import { buildEvidenceSpikeQuoteCandidates } from './pdfEvidenceNavigation'

describe('textNormalization', () => {
  it('applies the canonical frontend normalization contract', () => {
    expect(
      normalizeTextForEvidenceMatch('“Line\u00a0one”\n  and — line\u00adtwo , ( spaced )'),
    ).toBe('"Line one" and - linetwo, (spaced)')
  })

  it('collapses whitespace runs and trims accidental bracket and punctuation spacing', () => {
    expect(
      normalizeTextForEvidenceMatch('  Alpha\t\tbeta  ;  [ gamma ]  { delta }  '),
    ).toBe('Alpha beta; [gamma] {delta}')
  })

  it('preserves source indexes for normalized text-layer matching', () => {
    const source = 'Alpha\u00a0beta , ( gamma )'
    const map = buildNormalizedTextSourceMap(source)

    expect(map.text).toBe('Alpha beta, (gamma)')
    expect(map.sourceIndices).toHaveLength(map.text.length)
    expect(map.sourceIndices[0]).toBe(0)
    expect(map.sourceIndices.at(-1)).toBe(source.indexOf(')'))
  })

  it('derives deterministic sentence and fragment helpers from normalized text', () => {
    const input = 'First sentence stays intact after normalization. Second sentence continues with extra words.'

    expect(extractSentenceCandidate(input)).toBe('First sentence stays intact after normalization.')
    expect(splitNormalizedWords('Alpha\u00a0beta\n gamma')).toEqual(['Alpha', 'beta', 'gamma'])
  })

  it('strips lightweight markdown wrappers and ellipsis from evidence search text', () => {
    expect(
      sanitizeEvidenceSearchText(
        'all proteins changed in the allele lacking the *crb_C* isoform … in the connection of the `Crumbs` function',
      ),
    ).toBe(
      'all proteins changed in the allele lacking the crb_C isoform   in the connection of the Crumbs function',
    )
  })

  it('flattens attached angle-bracket superscripts for raw PDF text-layer matching', () => {
    const quote = 'Ptprc<a> (B6 CD45.1) and Esr1<tm1Ksk+/-> mice were purchased from JAX.'

    expect(flattenSuperscriptBrackets(quote, '')).toBe(
      'Ptprca (B6 CD45.1) and Esr1tm1Ksk+/- mice were purchased from JAX.',
    )
    expect(flattenSuperscriptBrackets(quote, ' ')).toBe(
      'Ptprc a (B6 CD45.1) and Esr1 tm1Ksk+/- mice were purchased from JAX.',
    )

    const candidates = buildEvidenceSpikeQuoteCandidates(quote).map((item) => item.query)
    expect(candidates).toContain(quote)
    expect(candidates).toContain('Ptprca (B6 CD45.1) and Esr1tm1Ksk+/- mice were purchased from JAX.')
    expect(candidates).toContain('Ptprc a (B6 CD45.1) and Esr1 tm1Ksk+/- mice were purchased from JAX.')

    // Adjacent split superscripts flatten completely while standalone angle brackets stay intact.
    expect(flattenSuperscriptBrackets('Esr1<tm1Ksk><+/-> and Ca<2><+> with <UAS:GFP>', '')).toBe(
      'Esr1tm1Ksk+/- and Ca2+ with <UAS:GFP>',
    )
  })
})
