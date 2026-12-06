import { describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'

import { render, screen } from '@/test/test-utils'

import ChatNoticeBars from './ChatNoticeBars'

function renderNoticeBars(overrides: Partial<React.ComponentProps<typeof ChatNoticeBars>> = {}) {
  const defaultProps: React.ComponentProps<typeof ChatNoticeBars> = {
    prepStatus: null,
    limitNotices: [],
    refinePrompt: null,
    refineText: '',
    weaviateConnected: true,
    showCurationDbWarning: false,
    isLoading: false,
    isReadingSelectionEmpty: false,
    isReadingBlocked: false,
    onRefineTextChange: vi.fn(),
    onRefineSubmit: vi.fn(),
    onSendQuickMessage: vi.fn(),
    onDismissRefinePrompt: vi.fn(),
  }

  return render(<ChatNoticeBars {...defaultProps} {...overrides} />)
}

describe('ChatNoticeBars', () => {
  it('auto-hides completely when healthy with no active notices', () => {
    const { container } = renderNoticeBars()
    expect(container).toBeEmptyDOMElement()
  })

  it('renders prepStatus and limitNotices as MUI Alerts with proper ARIA roles', () => {
    renderNoticeBars({
      prepStatus: { kind: 'success', message: 'Prepared 3 candidates for review.' },
      limitNotices: ['Results capped at 100 rows.'],
    })

    expect(screen.getByRole('status')).toHaveTextContent('Prepared 3 candidates for review.')
    expect(screen.getByRole('note')).toHaveTextContent('Results capped at 100 rows.')
  })

  it('renders refinePrompt with MUI TextField, single primary Send CTA, and secondary quick actions', async () => {
    const user = userEvent.setup()
    const onRefineTextChange = vi.fn()
    const onRefineSubmit = vi.fn()
    const onSendQuickMessage = vi.fn()
    const onDismissRefinePrompt = vi.fn()

    renderNoticeBars({
      refinePrompt: 'Query too broad. Please refine.',
      refineText: 'Limit 50 mouse',
      onRefineTextChange,
      onRefineSubmit,
      onSendQuickMessage,
      onDismissRefinePrompt,
    })

    expect(screen.getByRole('alert')).toHaveTextContent('Query too broad. Please refine.')

    const input = screen.getByPlaceholderText('e.g., Use limit 50 and add a species or provider filter')
    await user.type(input, '!')
    expect(onRefineTextChange).toHaveBeenCalled()

    const sendButton = screen.getByRole('button', { name: 'Send' })
    const limit50Button = screen.getByRole('button', { name: 'Proceed with limit 50' })
    const limit100Button = screen.getByRole('button', { name: 'Proceed with limit 100' })
    const dismissButton = screen.getByRole('button', { name: 'Dismiss' })

    // Single primary contained CTA; secondary options stay outlined/text (no twin solid red buttons).
    expect(sendButton).toHaveClass('MuiButton-contained')
    expect(limit50Button).toHaveClass('MuiButton-outlined')
    expect(limit100Button).toHaveClass('MuiButton-outlined')
    expect(dismissButton).toHaveClass('MuiButton-text')

    await user.click(sendButton)
    expect(onRefineSubmit).toHaveBeenCalledTimes(1)

    await user.click(limit50Button)
    expect(onSendQuickMessage).toHaveBeenCalledWith('Use limit 50 and add a species/provider filter.')

    await user.click(limit100Button)
    expect(onSendQuickMessage).toHaveBeenCalledWith('Use limit 100 and add a species/provider filter.')

    await user.click(dismissButton)
    expect(onDismissRefinePrompt).toHaveBeenCalledTimes(1)
  })

  it('renders Weaviate and Curation DB connection warnings via unified MUI Alerts', () => {
    renderNoticeBars({
      weaviateConnected: false,
      showCurationDbWarning: true,
    })

    const alerts = screen.getAllByRole('alert')
    expect(alerts).toHaveLength(2)
    expect(alerts[0]).toHaveTextContent('Weaviate database connection lost - PDF search unavailable')
    expect(alerts[1]).toHaveTextContent('Curation database connection lost - all database queries unavailable')
  })
})
