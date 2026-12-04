import { createRef } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import ChatMessageList from './ChatMessageList'
import type { ChatCssVariables, Message } from './types'

describe('chat review readiness', () => {
  it('renders ledger readiness separately from model prose', () => {
    const message: Message = {
      role: 'assistant', content: 'Everything is validated!', timestamp: new Date(), turnId: 'turn',
      validationReview: { pending_count: 1, results: [{ result_ref: 'saved', episode_id: 'episode', ready: false }] },
    }
    const props = {
      messages: [message], isLoading: false, progressMessage: '', flowProgress: null,
      messagesContainerRef: createRef<HTMLDivElement>(), chatCssVariables: {} as ChatCssVariables,
      sessionId: 'session', onCopyMessage: vi.fn(),
      onFeedbackClick: vi.fn(), onOpenCurationWorkspace: vi.fn().mockResolvedValue(null),
      onReviewAndCurateOpened: vi.fn(), onUnsupportedEvidenceReview: vi.fn(),
    }
    const view = render(<MemoryRouter><ChatMessageList {...props} /></MemoryRouter>)
    expect(props.messagesContainerRef.current).toBe(screen.getByTestId('messages-container'))
    expect(screen.getByRole('status')).toHaveTextContent('Validation review pending')
    expect(screen.getByRole('status')).toHaveTextContent('Final export and curation preparation are unavailable')
    view.rerender(<MemoryRouter><ChatMessageList {...props} messages={[{ ...message,
      validationReview: { pending_count: 0, results: [{ result_ref: 'saved', episode_id: 'episode', ready: true }] },
    }]} /></MemoryRouter>)
    expect(screen.getByRole('status')).toHaveTextContent('Validation review complete')
    view.rerender(<MemoryRouter><ChatMessageList {...props} messages={[{ ...message, validationReviewSnapshot: true }]} /></MemoryRouter>)
    expect(screen.getByRole('status')).toHaveTextContent('Review status at the time of this response: Pending.')
    expect(screen.getByRole('status')).not.toHaveTextContent('are unavailable')
  })
  it('preserves the user role and exact copied message in a separate action row', () => {
    const onCopyMessage = vi.fn()
    const content = 'A long question\nwith a second line'
    render(<MemoryRouter><ChatMessageList
      messages={[{ role: 'user', content, timestamp: new Date() }]}
      isLoading={false} progressMessage="" flowProgress={null}
      messagesContainerRef={createRef<HTMLDivElement>()} chatCssVariables={{} as ChatCssVariables}
      sessionId="session" onCopyMessage={onCopyMessage} onFeedbackClick={vi.fn()}
      onOpenCurationWorkspace={vi.fn()} onReviewAndCurateOpened={vi.fn()} onUnsupportedEvidenceReview={vi.fn()}
    /></MemoryRouter>)
    expect(screen.getByText('You')).toBeInTheDocument()
    const button = screen.getByRole('button', { name: 'Copy your message' })
    expect(button.parentElement).toHaveClass('user-message-actions')
    expect(button.closest('.message-content')).toBeNull()
    fireEvent.click(button)
    expect(onCopyMessage).toHaveBeenCalledWith(content)
  })

  it('renders reading_changed notices as subtle centered dividers instead of assistant bubbles', () => {
    render(<MemoryRouter><ChatMessageList
      messages={[
        {
          id: 'msg-1',
          role: 'user',
          content: 'Summarize the paper',
          timestamp: new Date('2026-12-04T12:00:00Z'),
        },
        {
          id: 'notice-1',
          role: 'assistant',
          type: 'reading_changed',
          content: 'Now reading: main.pdf',
          timestamp: new Date('2026-12-04T12:01:00Z'),
          readingNotice: {
            documentId: 'doc-1',
            readingCustomized: true,
            readingFileIds: ['file-main'],
            files: [{ fileId: 'file-main', displayName: 'main.pdf', role: 'main' }],
          },
        },
      ]}
      isLoading={false}
      progressMessage=""
      flowProgress={null}
      messagesContainerRef={createRef<HTMLDivElement>()}
      chatCssVariables={{} as ChatCssVariables}
      sessionId="session"
      onCopyMessage={vi.fn()}
      onFeedbackClick={vi.fn()}
      onOpenCurationWorkspace={vi.fn()}
      onReviewAndCurateOpened={vi.fn()}
      onUnsupportedEvidenceReview={vi.fn()}
    /></MemoryRouter>)

    const divider = screen.getByTestId('reading-changed-divider')
    expect(divider).toHaveTextContent('Now reading: Main paper')
    expect(divider).toHaveAttribute('title', 'Now reading: main.pdf (main paper)')
    expect(screen.queryByText('AI Assistant')).not.toBeInTheDocument()
  })

})
