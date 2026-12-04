import { describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'

import { render, screen } from '@/test/test-utils'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

import ChatHeader, { type ChatHeaderReadingControl } from './ChatHeader'

function renderHeader(
  activeDocument: { id: string; filename?: string | null } | null,
  reading: ChatHeaderReadingControl | null = null,
) {
  return render(
    <ChatHeader
      activeDocument={activeDocument}
      reading={reading}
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
}

// Wording approved by Chris on 23 Nov 2026 (a paper may be a text file, so not "PDF").
describe('ChatHeader wording', () => {
  it('names the active paper and offers to unload it', () => {
    renderHeader({ id: 'doc-1', filename: 'made-up-paper.md' })

    expect(screen.getByText('Active paper: made-up-paper.md')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Unload paper/ })).toHaveAttribute('title', 'Unload the active paper')
  })

  it('says no paper is loaded', () => {
    renderHeader(null)

    expect(screen.getByText('No paper loaded')).toBeInTheDocument()
  })

  it('keeps Active paper visible alongside the Reading menu and surfaces Reading errors', async () => {
    const user = userEvent.setup()
    const onRetryLoadFiles = vi.fn()
    const mainFile = singleMainPdfFile({
      documentId: 'doc-1',
      displayName: 'paper.pdf',
      pageCount: 5,
    })

    const view = renderHeader(
      { id: 'doc-1', filename: 'paper.pdf' },
      {
        readyFiles: [mainFile],
        selectedFileIds: [mainFile.file_id],
        isLoadingFiles: false,
        filesError: null,
        saveError: 'Failed to save Reading selection.',
        disabled: false,
        onChange: vi.fn(),
        onRetryLoadFiles,
      },
    )

    expect(screen.getByText('Active paper: paper.pdf')).toBeInTheDocument()
    expect(screen.getByText('Reading:')).toBeInTheDocument()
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
