import { useState } from 'react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { act, fireEvent, render, screen, waitFor } from '@/test/test-utils'

import FeedbackDialog from './FeedbackDialog'
import MessageActions from './MessageActions'
import { copyText } from './copyText'

vi.mock('./copyText', () => ({ copyText: vi.fn().mockResolvedValue(undefined) }))

const mockNavigate = vi.fn()

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom')
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  }
})

describe('MessageActions', () => {
  beforeEach(() => {
    mockNavigate.mockReset()
    vi.mocked(copyText).mockReset().mockResolvedValue(undefined)
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('renders inline Copy, Feedback, Agent Studio, and Debug ID actions without nested menus', () => {
    render(
      <MessageActions
        messageContent="A message"
        sessionId="session-123"
        traceId="trace-456"
        onFeedbackClick={vi.fn()}
      />,
    )

    expect(screen.queryByRole('button', { name: /show message actions/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /more actions/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()

    expect(screen.getAllByRole('button').map((button) => button.textContent)).toEqual([
      'Copy',
      'Feedback',
      'Agent Studio',
      'Debug ID',
    ])
  })

  it('navigates to Agent Studio with both durable session and trace params in one click', () => {
    render(
      <MessageActions
        messageContent="Investigate this assistant turn"
        sessionId="session-123"
        traceId="trace-456"
        onFeedbackClick={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Agent Studio' }))

    expect(mockNavigate).toHaveBeenCalledWith('/agent-studio?session_id=session-123&trace_id=trace-456')
  })

  it('navigates with only the durable session param when trace context is missing', () => {
    render(
      <MessageActions
        messageContent="Investigate this assistant turn"
        sessionId="session-123"
        onFeedbackClick={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Agent Studio' }))

    expect(mockNavigate).toHaveBeenCalledWith('/agent-studio?session_id=session-123')
  })

  it('navigates with only the trace param when durable session context is missing', () => {
    render(
      <MessageActions
        messageContent="Investigate this assistant turn"
        traceId="trace-456"
        onFeedbackClick={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Agent Studio' }))

    expect(mockNavigate).toHaveBeenCalledWith('/agent-studio?trace_id=trace-456')
  })

  it('copies message content, swaps label to Copied with polite announcement, and resets after 1.5s', async () => {
    vi.useFakeTimers()

    render(
      <MessageActions
        messageContent={'quoted\nmessage'}
        traceId="trace-123"
        onFeedbackClick={vi.fn()}
      />,
    )

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
      await Promise.resolve()
    })

    expect(copyText).toHaveBeenLastCalledWith('quoted\nmessage')
    expect(screen.getByRole('button', { name: 'Copied' })).toBeInTheDocument()
    const liveRegion = document.querySelector('[aria-live="polite"]')
    expect(liveRegion).toHaveTextContent('Message copied')

    act(() => {
      vi.advanceTimersByTime(1500)
    })

    expect(screen.getByRole('button', { name: 'Copy' })).toBeInTheDocument()
    expect(liveRegion).toHaveTextContent('')
  })

  it('copies Debug ID, swaps label to Copied with polite announcement, and resets after 1.5s', async () => {
    vi.useFakeTimers()

    render(
      <MessageActions
        messageContent="A message"
        traceId="trace-987"
        onFeedbackClick={vi.fn()}
      />,
    )

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Debug ID' }))
      await Promise.resolve()
    })

    expect(copyText).toHaveBeenLastCalledWith('trace-987')
    expect(screen.getByRole('button', { name: 'Copied' })).toBeInTheDocument()
    const liveRegion = document.querySelector('[aria-live="polite"]')
    expect(liveRegion).toHaveTextContent('Debug ID copied')

    act(() => {
      vi.advanceTimersByTime(1500)
    })

    expect(screen.getByRole('button', { name: 'Debug ID' })).toBeInTheDocument()
  })

  it('logs an error cleanly when copying trace ID fails', async () => {
    const user = userEvent.setup()
    const failure = new Error('Clipboard denied')
    const logged = vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.mocked(copyText).mockRejectedValue(failure)

    render(<MessageActions messageContent="message" traceId="trace" onFeedbackClick={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Debug ID' }))

    await waitFor(() => {
      expect(logged).toHaveBeenCalledWith('Failed to copy trace ID:', failure)
    })
    expect(screen.getByRole('button', { name: 'Debug ID' })).toBeInTheDocument()
    logged.mockRestore()
  })

  it('preserves optional Review & Curate action and omits Debug ID without a trace', () => {
    render(
      <MessageActions
        messageContent="message"
        reviewAndCurateTarget={{ sessionId: 'curation-session' }}
        onFeedbackClick={vi.fn()}
      />,
    )

    expect(screen.getAllByRole('button').map((button) => button.textContent)).toEqual([
      'Review & Curate',
      'Copy',
      'Feedback',
      'Agent Studio',
    ])
    expect(screen.queryByRole('button', { name: 'Debug ID' })).not.toBeInTheDocument()
  })

  it('keeps older turn actions accessible for keyboard navigation while marking latest state', async () => {
    const user = userEvent.setup()
    render(
      <MessageActions
        messageContent="older turn"
        isLatest={false}
        onFeedbackClick={vi.fn()}
      />,
    )

    const group = screen.getByRole('group', { name: 'Message actions' })
    expect(group).toHaveAttribute('data-latest', 'false')

    await user.tab()
    expect(screen.getByRole('button', { name: 'Copy' })).toHaveFocus()
    await user.tab()
    expect(screen.getByRole('button', { name: 'Feedback' })).toHaveFocus()
    await user.tab()
    expect(screen.getByRole('button', { name: 'Agent Studio' })).toHaveFocus()
  })

  it('opens the real modeless feedback dialog directly on click and closes it on Escape', async () => {
    const user = userEvent.setup()

    function FeedbackFixture() {
      const [open, setOpen] = useState(false)
      return (
        <>
          <MessageActions messageContent="message" onFeedbackClick={() => setOpen(true)} />
          <FeedbackDialog
            open={open}
            onClose={() => setOpen(false)}
            sessionId="session"
            onSubmit={async () => {}}
          />
        </>
      )
    }

    render(<FeedbackFixture />)
    await user.click(screen.getByRole('button', { name: 'Feedback' }))
    const field = await screen.findByPlaceholderText(/enter your detailed feedback here/i)
    await waitFor(() => expect(field).toHaveFocus())
    expect(screen.getByRole('dialog', { name: 'Provide Feedback' })).toBeInTheDocument()

    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })
})
