import { fireEvent, render, screen } from '@testing-library/react'
import { ThemeProvider } from '@mui/material/styles'
import { expect, it, vi } from 'vitest'

import { onPDFViewerNavigateEvidence } from '@/components/pdfViewer/pdfEvents'
import theme from '@/theme'
import { buildNavigationCommandFromChatEvidenceRecord } from './navigationSourceAdapters'
import EvidenceNavigationQuoteCard from './EvidenceNavigationQuoteCard'

it('renders a disabled unavailable state when no navigation command exists', () => {
  const navigateEvidence = vi.fn()
  const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)

  render(
    <ThemeProvider theme={theme}>
      <EvidenceNavigationQuoteCard
        appearance="workspace"
        ariaLabel="Evidence has no navigable PDF location"
        command={null}
        footerText="PDF navigation is unavailable for this evidence."
        quote="[missing evidence text]"
      />
    </ThemeProvider>,
  )

  const action = screen.getByRole('button', {
    name: 'Evidence has no navigable PDF location',
  })
  expect(action).toBeDisabled()
  expect(action).toHaveTextContent('This passage cannot be shown in the paper')
  expect(action).toHaveTextContent('PDF navigation is unavailable for this evidence.')

  fireEvent.click(action)

  expect(navigateEvidence).not.toHaveBeenCalled()
  unsubscribe()
})

for (const appearance of ['chat', 'workspace'] as const) {
  it(`keeps ${appearance} copy separate and available without PDF navigation`, () => {
    const copy = vi.fn()
    render(<ThemeProvider theme={theme}><EvidenceNavigationQuoteCard
      appearance={appearance} ariaLabel="Unavailable evidence" command={null}
      quote="A long quote" copyButtonAriaLabel="Copy evidence" onCopy={copy}
    /></ThemeProvider>)
    const nav = screen.getByRole('button', { name: 'Unavailable evidence' })
    const button = screen.getByRole('button', { name: 'Copy evidence' })
    expect(nav).toBeDisabled()
    expect(nav.contains(button)).toBe(false)
    expect(button.parentElement?.previousElementSibling).toBe(nav)
    fireEvent.click(button)
    expect(copy).toHaveBeenCalledOnce()
  })
}

it('renders multi-page passage chips for composite evidence and dispatches the selected passage index', () => {
  const navigateEvidence = vi.fn()
  const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
  const command = buildNavigationCommandFromChatEvidenceRecord({
    entity: 'crumbs (crb)',
    verified_quote: 'Page one sentence.\n\nPage six sentence.',
    page: 1,
    section: 'Abstract',
    chunk_id: 'chunk-p1',
    file_id: 'aaaaaaaa-0000-0000-0000-000000000001',
    file_name: 'sample_fly_publication.pdf',
    source_fragments: [
      {
        span_id: 'span-1',
        chunk_id: 'chunk-p1',
        page: 1,
        section: 'Abstract',
        text: 'Page one sentence.',
        file_id: 'aaaaaaaa-0000-0000-0000-000000000001',
      },
      {
        span_id: 'span-2',
        chunk_id: 'chunk-p6',
        page: 6,
        section: '2. Results and Discussion',
        text: 'Page six sentence.',
        file_id: 'aaaaaaaa-0000-0000-0000-000000000001',
      },
    ],
  })

  render(
    <ThemeProvider theme={theme}>
      <EvidenceNavigationQuoteCard
        appearance="chat"
        ariaLabel="Show composite crb evidence"
        command={command}
        quote="Page one sentence. Page six sentence."
      />
    </ThemeProvider>,
  )

  const nav = screen.getByRole('button', { name: 'Show composite crb evidence' })
  expect(nav).toHaveTextContent('pp. 1, 6 · 2 passages')

  const passageTwoChip = screen.getByRole('button', {
    name: 'Show passage 2 of 2 (page 6, 2. Results and Discussion) in the paper',
  })
  expect(nav.contains(passageTwoChip)).toBe(false)
  expect(passageTwoChip).toHaveAttribute('type', 'button')
  expect(passageTwoChip).toHaveTextContent('2 · p.6')

  fireEvent.click(passageTwoChip)
  expect(navigateEvidence).toHaveBeenCalledTimes(1)
  expect(navigateEvidence.mock.calls[0][0].detail.command.activeFragmentIndex).toBe(1)

  fireEvent.click(nav)
  expect(navigateEvidence).toHaveBeenCalledTimes(2)
  expect(navigateEvidence.mock.calls[1][0].detail.command.activeFragmentIndex).toBeUndefined()

  unsubscribe()
})

it('sorts multi-page summary labels ascending even when fragments arrive out of page order', () => {
  const command = buildNavigationCommandFromChatEvidenceRecord({
    entity: 'crb',
    verified_quote: 'Page six.\n\nPage one.',
    page: 6,
    section: 'Results',
    chunk_id: 'chunk-p6',
    file_id: 'aaaaaaaa-0000-0000-0000-000000000001',
    source_fragments: [
      { span_id: 'span-6', chunk_id: 'chunk-p6', page: 6, section: 'Results', text: 'Page six.' },
      { span_id: 'span-1', chunk_id: 'chunk-p1', page: 1, section: 'Abstract', text: 'Page one.' },
    ],
  })

  render(
    <ThemeProvider theme={theme}>
      <EvidenceNavigationQuoteCard
        appearance="chat"
        ariaLabel="Show unsorted multi-page evidence"
        command={command}
        quote="Page six. Page one."
      />
    </ThemeProvider>,
  )

  expect(screen.getByRole('button', { name: 'Show unsorted multi-page evidence' })).toHaveTextContent(
    'pp. 1, 6 · 2 passages',
  )
})

it('does not render passage chips for single-fragment evidence', () => {
  const command = buildNavigationCommandFromChatEvidenceRecord({
    entity: 'crb',
    verified_quote: 'Only one sentence.',
    page: 1,
    section: 'Abstract',
    chunk_id: 'chunk-p1',
    file_id: 'aaaaaaaa-0000-0000-0000-000000000001',
    source_fragments: [
      { span_id: 'span-1', chunk_id: 'chunk-p1', page: 1, section: 'Abstract', text: 'Only one sentence.' },
    ],
  })

  render(
    <ThemeProvider theme={theme}>
      <EvidenceNavigationQuoteCard
        appearance="chat"
        ariaLabel="Show single evidence"
        command={command}
        quote="Only one sentence."
      />
    </ThemeProvider>,
  )

  expect(screen.queryByTestId('evidence-quote-passage-chips')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Show single evidence' })).toHaveTextContent('p. 1 · Abstract')
})
