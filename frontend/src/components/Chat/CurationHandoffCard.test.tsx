import { describe, expect, it } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { render, screen } from '@testing-library/react'

import CurationHandoffCard, { extractCurationHandoff } from './CurationHandoffCard'

describe('extractCurationHandoff', () => {
  it('extracts review session ids and adapter keys from nested SSE details', () => {
    expect(
      extractCurationHandoff({
        type: 'CURATION_HANDOFF_READY',
        details: {
          review_session_ids: ['session-1', 'session-1', ' session-2 '],
          adapter_keys: ['topic_entity_tag', 'gene'],
          document_id: 'doc-42',
        },
      }),
    ).toEqual({
      reviewSessionIds: ['session-1', 'session-2'],
      adapterKeys: ['topic_entity_tag', 'gene'],
      documentId: 'doc-42',
    })
  })

  it('extracts curation_handoff metadata from persisted history payloads', () => {
    expect(
      extractCurationHandoff({
        flow_id: 'flow-1',
        curation_handoff: {
          review_session_ids: ['review-abc'],
          adapter_keys: ['gene'],
        },
      }),
    ).toEqual({
      reviewSessionIds: ['review-abc'],
      adapterKeys: ['gene'],
    })
  })

  it('returns null when review_session_ids is empty or missing', () => {
    expect(
      extractCurationHandoff({
        type: 'CURATION_HANDOFF_READY',
        details: { review_session_ids: [], adapter_keys: ['gene'] },
      }),
    ).toBeNull()
    expect(extractCurationHandoff({ type: 'CURATION_HANDOFF_READY', details: {} })).toBeNull()
    expect(extractCurationHandoff(null)).toBeNull()
  })
})

describe('CurationHandoffCard', () => {
  it('links directly to /curation/<id> when one review session is ready', () => {
    render(
      <MemoryRouter>
        <CurationHandoffCard
          handoff={{
            reviewSessionIds: ['review-session-123'],
            adapterKeys: ['topic_entity_tag'],
          }}
        />
      </MemoryRouter>,
    )

    expect(screen.getByTestId('curation-handoff-card')).toBeInTheDocument()
    expect(screen.getByText('Ready in Curation Review')).toBeInTheDocument()
    expect(
      screen.getByText('1 review session prepared for Topic Entity Tag.'),
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-session-123',
    )
  })

  it('renders per-session links and a queue link when multiple sessions are ready', () => {
    render(
      <MemoryRouter>
        <CurationHandoffCard
          handoff={{
            reviewSessionIds: ['review-gene-1', 'review-allele-2'],
            adapterKeys: ['gene', 'allele'],
          }}
        />
      </MemoryRouter>,
    )

    expect(screen.getByText('Ready in Curation Review')).toBeInTheDocument()
    expect(
      screen.getByText('2 review sessions are ready for curation review.'),
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open Gene Review' })).toHaveAttribute(
      'href',
      '/curation/review-gene-1',
    )
    expect(screen.getByRole('link', { name: 'Open Allele Review' })).toHaveAttribute(
      'href',
      '/curation/review-allele-2',
    )
    expect(screen.getByRole('link', { name: 'Open Curation Queue' })).toHaveAttribute(
      'href',
      '/curation',
    )
  })

  it('falls back to numbered session labels and generic summary when adapterKeys length differs from reviewSessionIds', () => {
    const { rerender } = render(
      <MemoryRouter>
        <CurationHandoffCard
          handoff={{
            reviewSessionIds: ['review-1', 'review-2'],
            adapterKeys: ['gene'],
          }}
        />
      </MemoryRouter>,
    )

    expect(screen.getByText('Gene')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open Review Session 1' })).toHaveAttribute(
      'href',
      '/curation/review-1',
    )
    expect(screen.getByRole('link', { name: 'Open Review Session 2' })).toHaveAttribute(
      'href',
      '/curation/review-2',
    )

    rerender(
      <MemoryRouter>
        <CurationHandoffCard
          handoff={{
            reviewSessionIds: ['review-single'],
            adapterKeys: ['gene', 'allele'],
          }}
        />
      </MemoryRouter>,
    )

    expect(screen.getByText('1 review session prepared.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-single',
    )
  })

  it('renders nothing when reviewSessionIds is empty', () => {
    const { container } = render(
      <MemoryRouter>
        <CurationHandoffCard
          handoff={{
            reviewSessionIds: [],
            adapterKeys: ['gene'],
          }}
        />
      </MemoryRouter>,
    )

    expect(container.firstChild).toBeNull()
  })
})
