import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'

import type { ChatReadingSummary } from '@/components/documents/FileReadingMenu'
import CurationFlows from './CurationFlows'

vi.mock('@/services/flowShortcutService', () => ({
  getFlowShortcuts: vi.fn(async () => ({ flow_ids: null, revision: 0 })),
  saveFlowShortcuts: vi.fn(async (flow_ids: string[], revision: number) => ({
    flow_ids,
    revision: revision + 1,
  })),
}))

const mockFetch = vi.fn()
global.fetch = mockFetch

function mockFlowList() {
  mockFetch.mockResolvedValue(
    new Response(
      JSON.stringify({
        flows: [
          {
            id: 'flow-1',
            visibility: 'private',
            project_id: null,
            shared_at: null,
            is_owner: true,
            user_id: 7,
            name: 'Gene Extraction',
            description: 'Extracts genes from active files',
            step_count: 2,
            execution_count: 1,
            last_executed_at: null,
            created_at: '2026-12-04T00:00:00Z',
            updated_at: '2026-12-04T00:00:00Z',
          },
        ],
        total: 1,
        page: 1,
        page_size: 50,
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ),
  )
}

function renderFlows(readingSummary: ChatReadingSummary | null = null, onExecuteFlow = vi.fn(async () => {})) {
  render(
    <MemoryRouter>
      <CurationFlows
        sessionId="session-1"
        sseEvents={[]}
        onExecuteFlow={onExecuteFlow}
        readingSummary={readingSummary}
      />
    </MemoryRouter>,
  )
  return { onExecuteFlow }
}

describe('CurationFlows Reading context', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockFlowList()
  })

  it('shows Runs on label and helper copy following the chat Reading choice', async () => {
    const { onExecuteFlow } = renderFlows({
      documentId: 'doc-1',
      readyFiles: [],
      selectedFileIds: ['file-1', 'file-2'],
      customized: false,
      label: 'Both files',
      tooltip: 'main.pdf (main paper), Table_S1.csv',
      isEmptySelection: false,
      isLoadingFiles: false,
    })

    expect(await screen.findByText('Gene Extraction')).toBeInTheDocument()
    expect(screen.getByText(/Runs on:/)).toHaveTextContent('Runs on: Both files')
    expect(screen.getByText("Follows the chat's Reading choice.")).toBeInTheDocument()
    expect(screen.queryByText('Select at least one file in Reading to run a flow.')).not.toBeInTheDocument()

    const runButton = screen.getByRole('button', { name: 'Run' })
    expect(runButton).toBeEnabled()
    await userEvent.click(runButton)
    await waitFor(() => {
      expect(onExecuteFlow).toHaveBeenCalledWith('flow-1')
    })
  })

  it('warns and disables Run flow when 0 files are selected in Reading', async () => {
    const { onExecuteFlow } = renderFlows({
      documentId: 'doc-1',
      readyFiles: [],
      selectedFileIds: [],
      customized: true,
      label: 'Nothing selected',
      tooltip: 'Nothing selected',
      isEmptySelection: true,
      isLoadingFiles: false,
    })

    expect(await screen.findByText('Gene Extraction')).toBeInTheDocument()
    expect(screen.getByText(/Runs on:/)).toHaveTextContent('Runs on: Nothing selected')
    expect(screen.getByText("Follows the chat's Reading choice.")).toBeInTheDocument()
    expect(screen.getByText('Select at least one file in Reading to run a flow.')).toBeInTheDocument()

    const runButton = screen.getByRole('button', { name: 'Run' })
    expect(runButton).toBeDisabled()
    expect(onExecuteFlow).not.toHaveBeenCalled()
  })

  it('shows unavailable state and disables Run flow when loading Reading files fails', async () => {
    renderFlows({
      documentId: 'doc-1',
      readyFiles: [],
      selectedFileIds: [],
      customized: false,
      label: 'Nothing selected',
      tooltip: 'Nothing selected',
      isEmptySelection: false,
      isLoadingFiles: false,
      filesError: 'Failed to fetch the paper files (500)',
    })

    expect(await screen.findByText('Gene Extraction')).toBeInTheDocument()
    expect(screen.getByText(/Runs on:/)).toHaveTextContent('Runs on: Unable to load files')
    expect(screen.getByText(/Unable to verify Reading files:/)).toBeInTheDocument()
    expect(screen.queryByText('Runs on: Nothing selected')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run' })).toBeDisabled()
  })

  it('keeps Run flow disabled for explicit empty selection even while files are still loading', async () => {
    renderFlows({
      documentId: 'doc-1',
      readyFiles: [],
      selectedFileIds: [],
      customized: true,
      label: 'Nothing selected',
      tooltip: 'Nothing selected',
      isEmptySelection: true,
      isLoadingFiles: true,
    })

    expect(await screen.findByText('Gene Extraction')).toBeInTheDocument()
    expect(screen.getByText(/Runs on:/)).toHaveTextContent('Runs on: Nothing selected')
    expect(screen.getByText('Select at least one file in Reading to run a flow.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run' })).toBeDisabled()
  })

  it('shows a non-blocking warning when supplements are still converting', async () => {
    renderFlows({
      documentId: 'doc-1',
      readyFiles: [
        {
          file_id: 'f-main',
          role: 'main',
          display_name: 'paper.pdf',
          display_mode: 'local_pdf',
          status: 'ready',
          tab_order: 0,
          page_count: 10,
          content_url: '/api/pdf-viewer/documents/doc-1/files/f-main/content',
          download_url: '/api/weaviate/documents/doc-1/files/f-main/download',
          text_url: null,
        },
      ],
      pendingSupplements: [
        { pending_key: 'k-s1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
        { pending_key: 'k-s2', display_name: 'Table_S2.pdf', state: 'waiting', pause_reason: null },
      ],
      selectedFileIds: ['f-main'],
      customized: false,
      label: 'Main paper',
      tooltip: 'paper.pdf (main paper)',
      isEmptySelection: false,
      isLoadingFiles: false,
    })

    expect(await screen.findByText('Gene Extraction')).toBeInTheDocument()
    const warning = screen.getByTestId('flows-pending-supplements-warning')
    expect(warning).toHaveTextContent(
      '2 supplements are still converting and will not be included in this flow run (Table_S1.xlsx, Table_S2.pdf).',
    )
    expect(screen.getByRole('button', { name: 'Run' })).toBeEnabled()
  })

  it('disables Run while initial paper files and pending-supplement status are still loading', async () => {
    renderFlows({
      documentId: 'doc-1',
      readyFiles: [],
      pendingSupplements: [],
      selectedFileIds: [],
      customized: false,
      label: 'Loading files…',
      tooltip: '',
      isEmptySelection: false,
      isLoadingFiles: true,
    })

    expect(await screen.findByText('Gene Extraction')).toBeInTheDocument()
    expect(screen.getByText('Loading files…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run' })).toBeDisabled()
  })
})
