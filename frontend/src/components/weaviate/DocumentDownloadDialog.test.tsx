import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, userEvent, waitFor } from '../../test/test-utils'
import {
  FOUR_FILES_PAYLOAD,
  SUPPLEMENTS_ONLY_PAYLOAD,
  singleMainPdfFile,
} from '@/components/pdfViewer/viewerFilesFixtures'
import DocumentDownloadDialog from './DocumentDownloadDialog'

describe('DocumentDownloadDialog', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      pdf_available: false,
      pdf_size: null,
      pdfx_json_available: false,
      pdfx_json_size: null,
      processed_json_available: true,
      processed_json_size: 128,
      source_markdown_available: true,
      source_markdown_size: 256,
      viewer_mode: 'text',
      filename: 'provider-paper.pdf',
    }), { status: 200 })))
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('shows provider source Markdown as downloadable for text-only documents', async () => {
    render(
      <DocumentDownloadDialog
        open
        documentId="doc-provider"
        onClose={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.getByText('Source Markdown')).toBeInTheDocument()
    })

    expect(screen.getByText('No local PDF is stored for this provider text import')).toBeInTheDocument()
    expect(screen.getByText('Provider-converted Markdown used for ingestion')).toBeInTheDocument()
    expect(screen.getByText('(256 Bytes)')).toBeInTheDocument()
  })

  it('shows both original PDF and provider source Markdown for PDF-backed provider imports', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      pdf_available: true,
      pdf_size: 1024,
      pdfx_json_available: false,
      pdfx_json_size: null,
      processed_json_available: true,
      processed_json_size: 128,
      source_markdown_available: true,
      source_markdown_size: 256,
      viewer_mode: 'local_pdf',
      filename: 'abc-ready-paper.pdf',
    }), { status: 200 })))

    render(
      <DocumentDownloadDialog
        open
        documentId="doc-provider-pdf"
        onClose={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.getByText('Original PDF')).toBeInTheDocument()
    })

    expect(screen.getByText('The original uploaded PDF document')).toBeInTheDocument()
    expect(screen.getByText('Source Markdown')).toBeInTheDocument()
    expect(screen.getByText('Provider-converted Markdown used for ingestion')).toBeInTheDocument()
    expect(screen.getByText('(1 KB)')).toBeInTheDocument()
    expect(screen.getByText('(256 Bytes)')).toBeInTheDocument()
    expect(screen.queryByText('No local PDF is stored for this provider text import')).not.toBeInTheDocument()
  })

  it('says a paper without a main file has no main-file downloads', async () => {
    // What /download-info returns for a paper that holds supplements only.
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      pdf_available: false,
      pdf_size: null,
      pdfx_json_available: false,
      pdfx_json_size: null,
      processed_json_available: false,
      processed_json_size: null,
      source_markdown_available: false,
      source_markdown_size: null,
      viewer_mode: null,
      has_main_file: false,
      source_provenance: null,
      filename: 'supplements-only-paper',
    }), { status: 200 })))

    render(
      <DocumentDownloadDialog
        open
        documentId="doc-no-main"
        onClose={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.getByText('Original PDF')).toBeInTheDocument()
    })

    expect(screen.getByText('This paper has no main file; it holds supplements only')).toBeInTheDocument()
    expect(screen.queryByText('The original uploaded PDF document')).not.toBeInTheDocument()
  })

  it('shows plural supplemental-files notice when multiple ready supplements exist and calls onOpenFilesInDetails', async () => {
    const user = userEvent.setup()
    const onOpenFilesInDetails = vi.fn()
    const docId = FOUR_FILES_PAYLOAD.document_id

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/weaviate/documents/${docId}/download-info`) {
        return new Response(JSON.stringify({
          pdf_available: true,
          pdf_size: 1024,
          pdfx_json_available: false,
          pdfx_json_size: null,
          processed_json_available: true,
          processed_json_size: 128,
          source_markdown_available: false,
          source_markdown_size: null,
          viewer_mode: 'local_pdf',
          filename: 'made-up-paper.pdf',
        }), { status: 200 })
      }
      if (url === `/api/pdf-viewer/documents/${docId}/files`) {
        // FOUR_FILES_PAYLOAD has 1 ready main, 2 ready supplements, and 1 pending supplement.
        return new Response(JSON.stringify(FOUR_FILES_PAYLOAD), { status: 200 })
      }
      throw new Error(`Unexpected fetch: ${url}`)
    }))

    render(
      <DocumentDownloadDialog
        open
        documentId={docId}
        onClose={vi.fn()}
        onOpenFilesInDetails={onOpenFilesInDetails}
      />,
    )

    expect(await screen.findByText('This paper also has 2 supplemental files.')).toBeInTheDocument()
    const openDetailsButton = screen.getByRole('button', { name: 'Open Files in Details' })
    await user.click(openDetailsButton)
    expect(onOpenFilesInDetails).toHaveBeenCalledWith(docId)
  })

  it('shows singular supplemental-files notice when exactly 1 ready supplement exists', async () => {
    const docId = SUPPLEMENTS_ONLY_PAYLOAD.document_id

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/weaviate/documents/${docId}/download-info`) {
        return new Response(JSON.stringify({
          pdf_available: false,
          pdf_size: null,
          pdfx_json_available: false,
          pdfx_json_size: null,
          processed_json_available: false,
          processed_json_size: null,
          source_markdown_available: false,
          source_markdown_size: null,
          viewer_mode: null,
          has_main_file: false,
          filename: 'supplements-only-paper',
        }), { status: 200 })
      }
      if (url === `/api/pdf-viewer/documents/${docId}/files`) {
        return new Response(JSON.stringify(SUPPLEMENTS_ONLY_PAYLOAD), { status: 200 })
      }
      throw new Error(`Unexpected fetch: ${url}`)
    }))

    render(
      <DocumentDownloadDialog
        open
        documentId={docId}
        onClose={vi.fn()}
        onOpenFilesInDetails={vi.fn()}
      />,
    )

    expect(await screen.findByText('This paper also has 1 supplemental file.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Open Files in Details' })).toBeInTheDocument()
  })

  it('hides supplemental-files notice when 0 ready supplements exist (including pending-only supplements)', async () => {
    const docId = FOUR_FILES_PAYLOAD.document_id

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/weaviate/documents/${docId}/download-info`) {
        return new Response(JSON.stringify({
          pdf_available: true,
          pdf_size: 1024,
          pdfx_json_available: false,
          pdfx_json_size: null,
          processed_json_available: true,
          processed_json_size: 128,
          source_markdown_available: false,
          source_markdown_size: null,
          viewer_mode: 'local_pdf',
          filename: 'made-up-paper.pdf',
        }), { status: 200 })
      }
      if (url === `/api/pdf-viewer/documents/${docId}/files`) {
        return new Response(JSON.stringify({
          document_id: docId,
          files: [
            singleMainPdfFile({ documentId: docId }),
            FOUR_FILES_PAYLOAD.files[3]!, // pending supplement
          ],
        }), { status: 200 })
      }
      throw new Error(`Unexpected fetch: ${url}`)
    }))

    render(
      <DocumentDownloadDialog
        open
        documentId={docId}
        onClose={vi.fn()}
        onOpenFilesInDetails={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.getByText('Original PDF')).toBeInTheDocument()
    })
    expect(screen.queryByText(/supplemental file/i)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Open Files in Details' })).not.toBeInTheDocument()
  })
})
