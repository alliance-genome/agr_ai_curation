import { describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'

import { render, screen, within } from '@/test/test-utils'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

import ChatHeader, { type ChatHeaderReadingControl } from './ChatHeader'

interface RenderHeaderOptions {
  activeDocument?: { id: string; filename?: string | null } | null
  reading?: ChatHeaderReadingControl | null
  normalizedSessionId?: string | null
  sessionIdCopied?: boolean
  memoryFileCount?: number | null
  isResetting?: boolean
  isUnloadingPDF?: boolean
  prepButtonDisabled?: boolean
  prepButtonLabel?: string
  onCopySessionId?: () => void
  onResetConversation?: () => void
  onUnloadPDF?: () => void
  onOpenPrepDialog?: () => void
}

function renderHeader(options: RenderHeaderOptions = {}) {
  const {
    activeDocument = null,
    reading = null,
    normalizedSessionId = null,
    sessionIdCopied = false,
    memoryFileCount = null,
    isResetting = false,
    isUnloadingPDF = false,
    prepButtonDisabled = false,
    prepButtonLabel = 'Prepare for Curation',
    onCopySessionId = vi.fn(),
    onResetConversation = vi.fn(),
    onUnloadPDF = vi.fn(),
    onOpenPrepDialog = vi.fn(),
  } = options

  return render(
    <ChatHeader
      activeDocument={activeDocument}
      reading={reading}
      conversationStatus={
        memoryFileCount === null
          ? null
          : {
              is_active: true,
              memory_stats: {
                memory_sizes: {
                  short_term: { file_count: memoryFileCount, size_mb: 0.1 },
                },
              },
            }
      }
      normalizedSessionId={normalizedSessionId}
      sessionIdCopied={sessionIdCopied}
      isResetting={isResetting}
      isUnloadingPDF={isUnloadingPDF}
      prepButtonDisabled={prepButtonDisabled}
      prepButtonLabel={prepButtonLabel}
      onCopySessionId={onCopySessionId}
      onResetConversation={onResetConversation}
      onUnloadPDF={onUnloadPDF}
      onOpenPrepDialog={onOpenPrepDialog}
    />,
  )
}

describe('ChatHeader', () => {
  it('renders a compact Chat header with primary Prepare for Curation CTA and quiet icon controls', async () => {
    const user = userEvent.setup()
    const onOpenPrepDialog = vi.fn()
    const onResetConversation = vi.fn()
    const onUnloadPDF = vi.fn()

    renderHeader({
      activeDocument: { id: 'doc-1', filename: 'made-up-paper.md' },
      normalizedSessionId: '31c45cf4-5dbf-48fe-811c-a9184351fe15',
      memoryFileCount: 2,
      onOpenPrepDialog,
      onResetConversation,
      onUnloadPDF,
    })

    expect(screen.getByRole('heading', { name: 'Chat' })).toBeInTheDocument()
    // Active paper filename, session ID, and memory count stay tucked inside the Session details popover.
    expect(screen.queryByText('made-up-paper.md')).not.toBeInTheDocument()
    expect(screen.queryByText(/31c45cf4/)).not.toBeInTheDocument()
    expect(screen.queryByText(/memory/i)).not.toBeInTheDocument()

    const prepButton = screen.getByRole('button', { name: 'Prepare for Curation' })
    await user.click(prepButton)
    expect(onOpenPrepDialog).toHaveBeenCalledTimes(1)

    const unloadButton = screen.getByRole('button', { name: 'Unload paper' })
    await user.click(unloadButton)
    expect(onUnloadPDF).toHaveBeenCalledTimes(1)

    const resetButton = screen.getByRole('button', { name: 'Reset Chat' })
    await user.click(resetButton)
    expect(onResetConversation).toHaveBeenCalledTimes(1)
  })

  it('hides Unload paper when no paper is loaded and shows "No paper loaded" in Session details', async () => {
    const user = userEvent.setup()
    renderHeader({ activeDocument: null })

    expect(screen.queryByRole('button', { name: /Unload paper/i })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Session details' }))
    const dialog = screen.getByRole('dialog', { name: 'Session details' })
    expect(within(dialog).getByText('No paper loaded')).toBeInTheDocument()
    expect(within(dialog).getByText('No active session')).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: 'Copy session ID' })).not.toBeInTheDocument()
    expect(within(dialog).getByText('0 items')).toBeInTheDocument()
  })

  it('shows active paper, copyable Session ID with Copied feedback, and memory count inside Session details popover', async () => {
    const user = userEvent.setup()
    const onCopySessionId = vi.fn()
    const longSessionId = '31c45cf4-5dbf-48fe-811c-a9184351fe15'

    const view = renderHeader({
      activeDocument: { id: 'doc-1', filename: 'paper-with-results.pdf' },
      normalizedSessionId: longSessionId,
      sessionIdCopied: false,
      memoryFileCount: 1,
      onCopySessionId,
    })

    await user.click(screen.getByRole('button', { name: 'Session details' }))
    const dialog = screen.getByRole('dialog', { name: 'Session details' })
    expect(within(dialog).getByText('paper-with-results.pdf')).toBeInTheDocument()
    expect(within(dialog).getByText(longSessionId)).toBeInTheDocument()
    expect(within(dialog).getByText('1 item')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Copy session ID' }))
    expect(onCopySessionId).toHaveBeenCalledTimes(1)

    view.rerender(
      <ChatHeader
        activeDocument={{ id: 'doc-1', filename: 'paper-with-results.pdf' }}
        reading={null}
        conversationStatus={{
          is_active: true,
          memory_stats: { memory_sizes: { short_term: { file_count: 1, size_mb: 0.1 } } },
        }}
        normalizedSessionId={longSessionId}
        sessionIdCopied={true}
        isResetting={false}
        isUnloadingPDF={false}
        prepButtonDisabled={false}
        prepButtonLabel="Prepare for Curation"
        onCopySessionId={onCopySessionId}
        onResetConversation={vi.fn()}
        onUnloadPDF={vi.fn()}
        onOpenPrepDialog={vi.fn()}
      />,
    )

    const status = within(screen.getByRole('dialog', { name: 'Session details' })).getByRole('status')
    expect(status).toHaveAttribute('aria-live', 'polite')
    expect(status).toHaveTextContent('Copied!')
  })

  it('renders the Reading picker inline and surfaces Reading load/save errors via MUI controls', async () => {
    const user = userEvent.setup()
    const onRetryLoadFiles = vi.fn()
    const mainFile = singleMainPdfFile({
      documentId: 'doc-1',
      displayName: 'paper.pdf',
      pageCount: 5,
    })

    const view = renderHeader({
      activeDocument: { id: 'doc-1', filename: 'paper.pdf' },
      reading: {
        readyFiles: [mainFile],
        selectedFileIds: [mainFile.file_id],
        isLoadingFiles: false,
        filesError: null,
        saveError: 'Failed to save Reading selection.',
        disabled: false,
        onChange: vi.fn(),
        onRetryLoadFiles,
      },
    })

    expect(screen.getByText('Reading')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Reading: Main paper/i })).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('Failed to save Reading selection.')

    view.rerender(
      <ChatHeader
        activeDocument={{ id: 'doc-1', filename: 'paper.pdf' }}
        reading={{
          readyFiles: [],
          selectedFileIds: [],
          isLoadingFiles: false,
          filesError: 'Failed to fetch paper files',
          saveError: null,
          disabled: false,
          onChange: vi.fn(),
          onRetryLoadFiles,
        }}
        conversationStatus={null}
        normalizedSessionId={null}
        sessionIdCopied={false}
        isResetting={false}
        isUnloadingPDF={false}
        prepButtonDisabled={false}
        prepButtonLabel="Prepare for Curation"
        onCopySessionId={vi.fn()}
        onResetConversation={vi.fn()}
        onUnloadPDF={vi.fn()}
        onOpenPrepDialog={vi.fn()}
      />,
    )

    expect(screen.getByRole('alert')).toHaveTextContent('Failed to fetch paper files')
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(onRetryLoadFiles).toHaveBeenCalledTimes(1)
  })
})
