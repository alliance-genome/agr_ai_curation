import { afterEach, describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '../../test/test-utils';
import DocumentDetailsDialog from './DocumentDetailsDialog';
import {
  normalizeDocumentDetailResponse,
  type DocumentDetailData,
  type DocumentSummary,
} from '../../services/weaviate';

const useDocumentMock = vi.fn();

vi.mock('../../services/weaviate', async () => {
  const actual = await vi.importActual<typeof import('../../services/weaviate')>('../../services/weaviate');
  return {
    ...actual,
    useDocument: (...args: unknown[]) => useDocumentMock(...args),
  };
});

const providerDocument: DocumentDetailData = normalizeDocumentDetailResponse({
  document_id: 'doc-provider',
  job_id: 'job-provider',
  user_id: 5,
  filename: 'provider.pdf',
  title: null,
  status: 'COMPLETED',
  upload_timestamp: '2026-06-26T00:00:00Z',
  processing_started_at: '2026-06-26T00:01:00Z',
  processing_completed_at: '2026-06-26T00:02:00Z',
  file_size_bytes: 1024,
  weaviate_tenant: 'tenant-user-1',
  chunk_count: 12,
  error_message: null,
  source_provenance: {
    provider: 'archive_gateway',
    provider_metadata: {
      display_label: 'Genome Archive',
      reference_label_priority: ['external_ids.catalog', 'reference_curie'],
    },
    reference_id: 'ref-123',
    reference_curie: 'ARCHIVE:101',
    source_file_id: 'source-pdf-1',
    pdf_artifact_id: 'source-pdf-1',
    converted_artifact_id: 'converted-md-1',
    external_ids: { catalog: 'CAT-123', accession: 'ACC-456' },
    source_md5: 'abc123',
    file_class: 'converted_merged_nxml',
    file_extension: 'md',
    artifact_status: 'ready',
    import_status: 'imported',
    access_scope: 'restricted',
    access_group_ids: ['GROUP'],
    viewer_mode: 'local_pdf',
  },
});

const providerSummary: DocumentSummary = {
  ...providerDocument.document,
  embeddingStatus: 'completed',
  vectorCount: 12,
};

describe('DocumentDetailsDialog', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('refetches the Files section with "Refresh details"', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ detail: { error: 'file_listing_failed' } }), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    useDocumentMock.mockReturnValue({
      data: providerDocument,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });
    render(<DocumentDetailsDialog open documentId="doc-provider" onClose={vi.fn()} />);
    const calls = (url: string) => fetchMock.mock.calls.filter((call) => String((call as unknown[])[0]) === url).length;
    const paperFiles = '/api/pdf-viewer/documents/doc-provider/files';
    const sourceFiles = '/api/weaviate/documents/doc-provider/source-files';
    await waitFor(() => {
      expect(calls(paperFiles)).toBe(1);
      expect(calls(sourceFiles)).toBe(1);
    });

    await userEvent.click(screen.getByRole('button', { name: 'refresh details' }));

    await waitFor(() => {
      expect(calls(paperFiles)).toBe(2);
      expect(calls(sourceFiles)).toBe(2);
    });
  });

  it('renders compact provider provenance without raw payload dumps', () => {
    useDocumentMock.mockReturnValue({
      data: providerDocument,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-provider"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Source')).toBeInTheDocument();
    expect(screen.getByText('Genome Archive')).toBeInTheDocument();
    expect(screen.getAllByText('CATALOG: CAT-123')).toHaveLength(1);
    expect(screen.queryByText('ARCHIVE:101')).not.toBeInTheDocument();
    expect(screen.getByText('CATALOG: CAT-123 · ACCESSION: ACC-456')).toBeInTheDocument();
    expect(screen.getByText('converted-md-1')).toBeInTheDocument();
    expect(screen.getByText('restricted')).toBeInTheDocument();
    expect(screen.getByText('Access groups')).toBeInTheDocument();
    expect(screen.getByText('GROUP')).toBeInTheDocument();
    expect(screen.getByText('Chunks: 12')).toBeInTheDocument();
    expect(screen.queryByText(/^Embedding:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/^Vectors:/)).not.toBeInTheDocument();
    expect(screen.queryByText('Processing & Embeddings')).not.toBeInTheDocument();
    expect(screen.queryByText('Chunk Preview')).not.toBeInTheDocument();
    expect(screen.queryByText('Pipeline Stage')).not.toBeInTheDocument();
    expect(screen.queryByText('Related Documents')).not.toBeInTheDocument();
    expect(screen.queryByText('Metadata')).not.toBeInTheDocument();
    expect(screen.queryByText('conversion_request')).not.toBeInTheDocument();
  });

  it('does not relabel access groups as a missing access scope', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          sourceProvenance: {
            ...providerDocument.document.sourceProvenance!,
            accessScope: null,
            accessGroupIds: ['GROUP'],
          },
        },
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog open documentId="doc-provider" onClose={vi.fn()} />,
    );

    expect(screen.getByText('Access').parentElement).toHaveTextContent('Access—');
    expect(screen.getByText('Access groups')).toBeInTheDocument();
    expect(screen.getByText('GROUP')).toBeInTheDocument();
  });

  it('shows the backend processing error when detail loading succeeded', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          processingStatus: 'failed',
          errorMessage: 'Document parsing failed',
        },
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-provider"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Document parsing failed')).toBeInTheDocument();
  });

  it('disables mutating actions during a stage-specific processing status', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          processingStatus: 'embedding',
        },
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-provider"
        onClose={vi.fn()}
        onDelete={vi.fn()}
        onReembed={vi.fn()}
      />,
    );

    expect(screen.getByRole('button', { name: 'Re-embed' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Delete' })).toBeDisabled();
  });

  it('renders ordinary uploaded documents as local PDF provenance', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          id: 'doc-local',
          filename: 'local.pdf',
          sourceProvenance: null,
        },
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-local"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Local PDF')).toBeInTheDocument();
    expect(screen.getByText('Uploaded PDF')).toBeInTheDocument();
    expect(screen.queryByText('local_pdf')).not.toBeInTheDocument();
  });

  it('renders sparse provider provenance as a provider import', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          id: 'doc-sparse',
          filename: 'sparse.pdf',
          sourceProvenance: {
            provider: 'mock_literature',
            referenceId: null,
            referenceCurie: null,
            sourceFileId: null,
            pdfArtifactId: null,
            convertedArtifactId: null,
            externalIds: null,
            sourceMd5: null,
            fileClass: null,
            fileExtension: null,
            artifactStatus: null,
            importStatus: null,
            importedAt: null,
            accessScope: null,
            accessGroupIds: null,
            viewerMode: null,
          },
        },
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-sparse"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('mock_literature')).toBeInTheDocument();
    expect(screen.getByText('Provider presentation metadata missing')).toBeInTheDocument();
  });

  it('does not show stale summary provenance after loaded detail returns null provenance', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          id: 'doc-null',
          filename: 'null.pdf',
          sourceProvenance: null,
        },
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-null"
        documentSummary={providerSummary}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Local PDF')).toBeInTheDocument();
    expect(screen.getByText('Uploaded PDF')).toBeInTheDocument();
    expect(screen.queryByText('Genome Archive')).not.toBeInTheDocument();
  });

  it('shows a paper without a main file with no file size', () => {
    // The detail the backend returns for a paper that holds supplements only.
    const supplementsOnly = normalizeDocumentDetailResponse({
      document_id: 'doc-no-main',
      job_id: null,
      user_id: 5,
      filename: 'supplements-only-paper',
      title: null,
      status: 'COMPLETED',
      upload_timestamp: '2026-11-21T00:00:00Z',
      processing_started_at: null,
      processing_completed_at: null,
      file_size_bytes: null,
      weaviate_tenant: 'tenant-user-1',
      chunk_count: 3,
      error_message: null,
      source_provenance: null,
    });
    useDocumentMock.mockReturnValue({
      data: supplementsOnly,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });

    render(
      <DocumentDetailsDialog
        open
        documentId="doc-no-main"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getAllByText('supplements-only-paper').length).toBeGreaterThan(0);
    expect(screen.getByText('File Size').parentElement).toHaveTextContent('—');
  });

  it('invalidates the removed document without calling refetch on empty documentId and triggers latest onRefreshRequested when closed mid-removal', async () => {
    const user = userEvent.setup();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    const refetchMock = vi.fn();
    const staleRefresh = vi.fn();
    const latestRefresh = vi.fn();

    let resolveDelete!: (response: Response) => void;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/pdf-viewer/documents/doc-provider/files' && method === 'GET') {
        return new Response(
          JSON.stringify({
            document_id: 'doc-provider',
            files: [
              {
                file_id: 'file-main',
                role: 'main',
                display_name: 'provider.pdf',
                display_mode: 'local_pdf',
                status: 'ready',
                tab_order: 0,
                page_count: 5,
                content_url: '/api/pdf-viewer/documents/doc-provider/files/file-main/content',
                download_url: '/api/weaviate/documents/doc-provider/files/file-main/download',
                text_url: null,
              },
              {
                file_id: 'file-supp',
                role: 'supplement',
                display_name: 'Table_S1.xlsx',
                display_mode: 'text',
                status: 'ready',
                tab_order: 1,
                page_count: null,
                content_url: null,
                download_url: '/api/weaviate/documents/doc-provider/files/file-supp/download',
                text_url: '/api/pdf-viewer/documents/doc-provider/files/file-supp/text',
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/weaviate/documents/doc-provider/source-files' && method === 'GET') {
        return new Response(
          JSON.stringify({ files: [], not_shown_count: 0, duplicate_copies_count: 0 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.startsWith('/api/weaviate/pdf-jobs?') && method === 'GET') {
        return new Response(
          JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/weaviate/documents/doc-provider/files/file-supp/removal-check' && method === 'GET') {
        return new Response(
          JSON.stringify({
            document_id: 'doc-provider',
            file_id: 'file-supp',
            removable: true,
            error: null,
            newest_result_quotes_file: false,
            has_review_session: false,
            review_and_curate_would_refuse: false,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/weaviate/documents/doc-provider/files/file-supp' && method === 'DELETE') {
        return new Promise<Response>((resolve) => {
          resolveDelete = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    useDocumentMock.mockReturnValue({
      data: providerDocument,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: refetchMock,
    });

    try {
      const view = render(
        <QueryClientProvider client={queryClient}>
          <DocumentDetailsDialog
            open
            documentId="doc-provider"
            onClose={vi.fn()}
            onRefreshRequested={staleRefresh}
          />
        </QueryClientProvider>,
      );

      const removeButton = await screen.findByRole('button', { name: 'Remove Table_S1.xlsx' });
      await waitFor(() => expect(removeButton).toBeEnabled());
      await user.click(removeButton);

      const confirmDialog = await screen.findByRole('dialog', { name: 'Remove Table_S1.xlsx?' });
      await user.click(within(confirmDialog).getByRole('button', { name: 'Remove file' }));

      // Close the details dialog (documentId becomes null) and swap onRefreshRequested while DELETE is in flight.
      view.rerender(
        <QueryClientProvider client={queryClient}>
          <DocumentDetailsDialog
            open={false}
            documentId={null}
            onClose={vi.fn()}
            onRefreshRequested={latestRefresh}
          />
        </QueryClientProvider>,
      );

      resolveDelete(
        new Response(
          JSON.stringify({
            document_id: 'doc-provider',
            file_id: 'file-supp',
            removed: true,
            cleanup_finished: true,
            ready_file_count: 1,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );

      await waitFor(() => {
        expect(latestRefresh).toHaveBeenCalledTimes(1);
      });
      expect(staleRefresh).not.toHaveBeenCalled();
      expect(refetchMock).not.toHaveBeenCalled();
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['document', 'doc-provider'] });
      expect(
        fetchMock.mock.calls.some(([url]) => String(url) === '/api/weaviate/documents/'),
      ).toBe(false);
    } finally {
      invalidateSpy.mockRestore();
    }
  });

  describe('paper delete confirmation', () => {
    it('opens the shared confirmation dialog naming the paper without deleting until confirmed, and restores focus on Cancel and Escape', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn();
      const onClose = vi.fn();

      useDocumentMock.mockReturnValue({
        data: {
          ...providerDocument,
          document: {
            ...providerDocument.document,
            title: 'Approved Paper Title',
          },
        },
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={onClose}
          onDelete={onDelete}
        />,
      );

      const deleteButton = screen.getByRole('button', { name: 'Delete' });
      await user.click(deleteButton);

      expect(onDelete).not.toHaveBeenCalled();

      let confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      expect(confirmDialog).toHaveAccessibleDescription(
        '"Approved Paper Title" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
      );
      const cancelButton = within(confirmDialog).getByRole('button', { name: 'Cancel' });
      expect(cancelButton).toHaveFocus();

      await user.click(cancelButton);
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).not.toHaveBeenCalled();
      expect(onClose).not.toHaveBeenCalled();
      expect(deleteButton).toHaveFocus();

      await user.click(deleteButton);
      confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      expect(within(confirmDialog).getByRole('button', { name: 'Cancel' })).toHaveFocus();

      await user.keyboard('{Escape}');
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).not.toHaveBeenCalled();
      expect(onClose).not.toHaveBeenCalled();
      expect(deleteButton).toHaveFocus();
    });

    it('falls back to filename in the confirmation dialog when title is null', async () => {
      const user = userEvent.setup();
      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={vi.fn()}
          onDelete={vi.fn()}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'Delete' }));

      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      expect(confirmDialog).toHaveAccessibleDescription(
        '"provider.pdf" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
      );
    });

    it('sends one delete request on confirm, locks dialog controls while in flight, and closes after completion', async () => {
      const user = userEvent.setup();
      let resolveDelete!: () => void;
      const onDelete = vi.fn(
        () =>
          new Promise<void>((resolve) => {
            resolveDelete = resolve;
          }),
      );
      const onRefreshRequested = vi.fn().mockResolvedValue(undefined);
      const onClose = vi.fn();

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={onClose}
          onDelete={onDelete}
          onRefreshRequested={onRefreshRequested}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'Delete' }));
      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });

      // Rapid double-click must send only one delete request.
      fireEvent.click(confirmButton);
      fireEvent.click(confirmButton);

      expect(onDelete).toHaveBeenCalledTimes(1);
      expect(onDelete).toHaveBeenCalledWith('doc-provider');

      const deletingButton = await within(confirmDialog).findByRole('button', { name: 'Deleting…' });
      expect(deletingButton).toBeDisabled();
      expect(within(confirmDialog).getByRole('button', { name: 'Cancel' })).toBeDisabled();

      // Escape and backdrop click cannot dismiss while deletion is in flight.
      await user.keyboard('{Escape}');
      const backdrops = document.querySelectorAll('.MuiBackdrop-root');
      fireEvent.click(backdrops[backdrops.length - 1] as HTMLElement);
      expect(screen.getByRole('dialog', { name: 'Delete this paper?' })).toBeInTheDocument();
      expect(onClose).not.toHaveBeenCalled();

      resolveDelete();

      await waitFor(() => {
        expect(onRefreshRequested).toHaveBeenCalledTimes(1);
        expect(onClose).toHaveBeenCalledTimes(1);
      });
      expect(onDelete).toHaveBeenCalledTimes(1);
    });

    it('keeps the details dialog open, shows the error, and re-enables Delete when deletion fails', async () => {
      const user = userEvent.setup();
      let rejectDelete!: (error: Error) => void;
      const onDelete = vi.fn(
        () =>
          new Promise<void>((_resolve, reject) => {
            rejectDelete = reject;
          }),
      );
      const onClose = vi.fn();

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={onClose}
          onDelete={onDelete}
        />,
      );

      const deleteButton = screen.getByRole('button', { name: 'Delete' });
      await user.click(deleteButton);

      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      await user.click(within(confirmDialog).getByRole('button', { name: 'Delete paper' }));

      expect(await within(confirmDialog).findByRole('button', { name: 'Deleting…' })).toBeDisabled();

      rejectDelete(new Error('Delete failed on server'));

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.getByText('Delete failed on server')).toBeInTheDocument();
      expect(deleteButton).toBeEnabled();
      expect(deleteButton).toHaveFocus();
    });

    it('sends only one delete request on double-click even when the first request rejects immediately', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn().mockRejectedValue(new Error('Conflict: paper is locked'));
      const onClose = vi.fn();

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={onClose}
          onDelete={onDelete}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'Delete' }));
      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });

      await user.dblClick(confirmButton);

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).toHaveBeenCalledTimes(1);
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.getByText('Conflict: paper is locked')).toBeInTheDocument();
    });

    it('does not delete if Delete paper is clicked during the exit animation after Escape', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn();

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={vi.fn()}
          onDelete={onDelete}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'Delete' }));
      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });

      await user.keyboard('{Escape}');
      expect(confirmButton).toBeDisabled();
      fireEvent.click(confirmButton);

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).not.toHaveBeenCalled();
    });

    it('still allows dismissing the details dialog via header close while Re-embed is in flight', async () => {
      const user = userEvent.setup();
      const onReembed = vi.fn(() => new Promise<void>(() => {}));
      const onClose = vi.fn();

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={onClose}
          onReembed={onReembed}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'Re-embed' }));
      const headerCloseButton = screen.getByRole('button', { name: 'close details dialog' });
      expect(headerCloseButton).toBeEnabled();
      await user.click(headerCloseButton);

      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('disables confirmation while keeping Cancel available if the paper becomes busy while confirm is open', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn();

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      const view = render(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={vi.fn()}
          onDelete={onDelete}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'Delete' }));
      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });
      const cancelButton = within(confirmDialog).getByRole('button', { name: 'Cancel' });
      expect(confirmButton).toBeEnabled();

      useDocumentMock.mockReturnValue({
        data: {
          ...providerDocument,
          document: {
            ...providerDocument.document,
            processingStatus: 'embedding',
          },
        },
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      view.rerender(
        <DocumentDetailsDialog
          open
          documentId="doc-provider"
          onClose={vi.fn()}
          onDelete={onDelete}
        />,
      );

      expect(confirmButton).toBeDisabled();
      expect(cancelButton).toBeEnabled();
      fireEvent.click(confirmButton);
      expect(onDelete).not.toHaveBeenCalled();

      await user.click(cancelButton);
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).not.toHaveBeenCalled();
    });

    it('scrolls and focuses the Files section when opened with focusSection="files" and cached details', async () => {
      const scrollIntoViewMock = vi.fn();
      const originalScrollIntoView = Element.prototype.scrollIntoView;
      Element.prototype.scrollIntoView = scrollIntoViewMock;

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      const cachedSummary = {
        ...providerDocument.document,
        embeddingStatus: 'completed',
        vectorCount: 10,
      };

      try {
        const view = render(
          <DocumentDetailsDialog
            open={false}
            documentId="doc-provider"
            documentSummary={cachedSummary}
            focusSection={null}
            onClose={vi.fn()}
          />,
        );

        view.rerender(
          <DocumentDetailsDialog
            open={true}
            documentId="doc-provider"
            documentSummary={cachedSummary}
            focusSection="files"
            onClose={vi.fn()}
          />,
        );

        const filesSection = await screen.findByTestId('document-details-files-section');
        await waitFor(() => {
          expect(filesSection).toHaveFocus();
        });
        expect(scrollIntoViewMock).toHaveBeenCalledWith({ block: 'nearest' });
      } finally {
        Element.prototype.scrollIntoView = originalScrollIntoView;
      }
    });
  });
});
