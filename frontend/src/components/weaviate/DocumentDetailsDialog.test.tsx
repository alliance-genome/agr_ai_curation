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
    expect(screen.getByText('ARCHIVE:101')).toBeInTheDocument();
    expect(screen.queryByText(/^CATALOG: CAT-123$/)).not.toBeInTheDocument();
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

  it('renders ordinary uploaded documents as unlinked uploaded PDF provenance', () => {
    useDocumentMock.mockReturnValue({
      data: {
        ...providerDocument,
        document: {
          ...providerDocument.document,
          id: 'doc-local',
          filename: 'local.pdf',
          sourceProvenance: null,
          referenceLink: null,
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

    const sourceSection = screen.getByTestId('document-details-source-section');
    expect(within(sourceSection).getByText('Origin')).toBeInTheDocument();
    expect(within(sourceSection).getByText('Uploaded PDF')).toBeInTheDocument();
    expect(within(sourceSection).getByText('Not linked')).toBeInTheDocument();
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

    const sourceSection = screen.getByTestId('document-details-source-section');
    expect(within(sourceSection).getByText('mock_literature')).toBeInTheDocument();
    expect(within(sourceSection).getByText('Imported from mock_literature')).toBeInTheDocument();
    expect(within(sourceSection).getByText('Not available')).toBeInTheDocument();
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

    const sourceSection = screen.getByTestId('document-details-source-section');
    expect(within(sourceSection).getByText('Uploaded PDF')).toBeInTheDocument();
    expect(within(sourceSection).getByText('Not linked')).toBeInTheDocument();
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

  describe('ABC reference linking and unlinking in Source section', () => {
    const abcProviderConfig = {
      provider: 'abc_literature',
      import_enabled: true,
      presentation: {
        display_label: 'ABC Literature',
        short_label: 'ABC',
        identifier_examples: ['PMID:23970418', 'AGRKB:101000000055784'],
        reference_label_priority: ['external_ids.pmid', 'reference_curie'],
      },
    };

    it('keeps Files stacked above Source and shows Imported from ABC badge with no Unlink button for ABC-imported papers', () => {
      const abcImportedDoc = normalizeDocumentDetailResponse({
        document_id: 'doc-abc-imported',
        job_id: null,
        user_id: 5,
        filename: 'abc-paper.pdf',
        title: 'ABC Imported Paper',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 15,
        error_message: null,
        source_provenance: {
          provider: 'abc_literature',
          provider_metadata: {
            display_label: 'ABC Literature',
            short_label: 'ABC',
            // Production ABC ranks external_ids.fbrf ahead of reference_curie for the compact Library list.
            reference_label_priority: ['external_ids.fbrf', 'reference_curie', 'external_ids.pmid'],
          },
          reference_curie: 'AGRKB:101000000055784',
          external_ids: { fbrf: 'FBrf0123456', pmid: '23970418', doi: '10.1234/abc' },
          source_md5: 'md5-abc-123',
          import_status: 'imported',
          viewer_mode: 'local_pdf',
        },
        reference_link: null,
      });

      useDocumentMock.mockReturnValue({
        data: abcImportedDoc,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(<DocumentDetailsDialog open documentId="doc-abc-imported" onClose={vi.fn()} />);

      const filesSection = screen.getByTestId('document-details-files-section');
      const sourceSection = screen.getByTestId('document-details-source-section');
      expect(filesSection.compareDocumentPosition(sourceSection) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

      expect(within(sourceSection).getByText('Imported from ABC')).toBeInTheDocument();
      expect(within(sourceSection).getByText('Origin')).toBeInTheDocument();
      expect(within(sourceSection).getByText('ABC Literature')).toBeInTheDocument();
      expect(within(sourceSection).getByText('ABC Reference')).toBeInTheDocument();
      expect(within(sourceSection).getByText('AGRKB:101000000055784')).toBeInTheDocument();
      expect(within(sourceSection).queryByText(/^FBRF: FBrf0123456$/)).not.toBeInTheDocument();
      expect(
        within(sourceSection).getByText('FBRF: FBrf0123456 · PMID: 23970418 · DOI: 10.1234/abc'),
      ).toBeInTheDocument();
      expect(within(sourceSection).queryByRole('button', { name: 'Unlink' })).not.toBeInTheDocument();
      expect(within(sourceSection).queryByRole('button', { name: /Link/ })).not.toBeInTheDocument();
    });

    it('links an unlinked uploaded PDF through the shared two-step modal and invalidates both Documents and Curation caches', async () => {
      const user = userEvent.setup();
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
      const refetchMock = vi.fn().mockResolvedValue(undefined);
      const onRefreshRequested = vi.fn().mockResolvedValue(undefined);

      const unlinkedUpload = normalizeDocumentDetailResponse({
        document_id: 'doc-upload-unlinked',
        job_id: null,
        user_id: 5,
        filename: 'curated-upload.pdf',
        title: 'Uploaded Study Title',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 8,
        error_message: null,
        source_provenance: null,
        reference_link: null,
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url === '/api/weaviate/documents/source-provider' && method === 'GET') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/pdf-viewer/documents/doc-upload-unlinked/files' && method === 'GET') {
          return new Response(
            JSON.stringify({
              document_id: 'doc-upload-unlinked',
              files: [
                {
                  file_id: 'file-main',
                  role: 'main',
                  display_name: 'curated-upload.pdf',
                  display_mode: 'local_pdf',
                  status: 'ready',
                  tab_order: 0,
                  page_count: 6,
                  content_url: '/api/pdf-viewer/documents/doc-upload-unlinked/files/file-main/content',
                  download_url: '/api/weaviate/documents/doc-upload-unlinked/files/file-main/download',
                  text_url: null,
                },
              ],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?') && method === 'GET') {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-upload-unlinked/reference/find' && method === 'POST') {
          return new Response(
            JSON.stringify({
              status: 'found',
              message: 'Check that this is the same paper before linking it.',
              reference_curie: 'AGRKB:101000000055784',
              reference_title: 'Canonical ABC Paper Title',
              provider: 'abc_literature',
              external_ids: { pmid: '23970418', doi: '10.1234/example' },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url === '/api/weaviate/documents/doc-upload-unlinked/reference' && method === 'PUT') {
          return new Response(
            JSON.stringify({
              status: 'linked',
              message: 'Linked this paper to AGRKB:101000000055784.',
              reference_curie: 'AGRKB:101000000055784',
              reference_title: 'Canonical ABC Paper Title',
              provider: 'abc_literature',
              external_ids: { pmid: '23970418', doi: '10.1234/example' },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      useDocumentMock.mockReturnValue({
        data: unlinkedUpload,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: refetchMock,
      });

      try {
        render(
          <QueryClientProvider client={queryClient}>
            <DocumentDetailsDialog
              open
              documentId="doc-upload-unlinked"
              onClose={vi.fn()}
              onRefreshRequested={onRefreshRequested}
            />
          </QueryClientProvider>,
        );

        // Per-file Download button inside DocumentFilesSection remains preserved.
        expect(
          await screen.findByRole('button', { name: 'Download PDF for curated-upload.pdf' }),
        ).toBeInTheDocument();

        const sourceSection = screen.getByTestId('document-details-source-section');
        const linkButton = await within(sourceSection).findByRole('button', { name: 'Link to ABC' });
        expect(linkButton).toHaveStyle({ whiteSpace: 'nowrap', flexShrink: '0' });
        expect(within(sourceSection).getByText('Origin')).toBeInTheDocument();
        expect(within(sourceSection).getByText('Uploaded PDF')).toBeInTheDocument();
        expect(within(sourceSection).getByText('ABC Reference')).toBeInTheDocument();
        expect(within(sourceSection).getByText('Not linked')).toBeInTheDocument();

        await user.click(linkButton);

        const linkDialog = await screen.findByRole('dialog', { name: 'Link to ABC Literature' });
        await user.type(within(linkDialog).getByLabelText('Identifier'), 'PMID:23970418');
        await user.click(within(linkDialog).getByRole('button', { name: 'Find' }));

        expect(await within(linkDialog).findByText('Is this the same paper?')).toBeInTheDocument();
        expect(within(linkDialog).getByText('Uploaded Study Title')).toBeInTheDocument();
        expect(within(linkDialog).getByText('Canonical ABC Paper Title')).toBeInTheDocument();
        expect(within(linkDialog).getByText('AGRKB:101000000055784')).toBeInTheDocument();
        expect(within(linkDialog).getByText('PMID: 23970418 · DOI: 10.1234/example')).toBeInTheDocument();

        await user.click(within(linkDialog).getByRole('button', { name: 'Link this paper' }));

        await waitFor(() => {
          expect(screen.queryByRole('dialog', { name: 'Link to ABC Literature' })).not.toBeInTheDocument();
        });
        expect(refetchMock).toHaveBeenCalledWith({ throwOnError: true });
        expect(onRefreshRequested).toHaveBeenCalledTimes(1);
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['documents'] });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ['document', 'doc-upload-unlinked'],
          refetchType: 'none',
        });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-workspace'] });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-session-list'] });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-flow-run-sessions'] });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-next-session'] });
      } finally {
        invalidateSpy.mockRestore();
      }
    });

    it('displays curator-linked PMID/DOI and unlinks after confirmation with cross-tab cache invalidation', async () => {
      const user = userEvent.setup();
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
      const cancelSpy = vi.spyOn(queryClient, 'cancelQueries');
      const removeSpy = vi.spyOn(queryClient, 'removeQueries');
      const refetchMock = vi.fn().mockResolvedValue({ data: undefined });
      const onRefreshRequested = vi.fn().mockResolvedValue(undefined);

      const linkedUpload = normalizeDocumentDetailResponse({
        document_id: 'doc-upload-linked',
        job_id: null,
        user_id: 5,
        filename: 'linked-upload.pdf',
        title: 'Linked Upload Study',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 8,
        error_message: null,
        source_provenance: null,
        reference_link: {
          provider: 'abc_literature',
          reference_curie: 'AGRKB:101000000055784',
          reference_source: 'curator_link',
          reference_title: 'Canonical ABC Paper Title',
          external_ids: { pmid: '23970418', doi: '10.1234/example' },
          linked_at: '2026-12-03T12:00:00Z',
        },
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url === '/api/weaviate/documents/source-provider' && method === 'GET') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/pdf-viewer/documents/doc-upload-linked/files' && method === 'GET') {
          return new Response(JSON.stringify({ document_id: 'doc-upload-linked', files: [] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-upload-linked/source-files' && method === 'GET') {
          return new Response(
            JSON.stringify({
              provider: 'abc_literature',
              reference_id: '55',
              reference_curie: 'AGRKB:101000000055784',
              main_status: 'ready',
              not_shown_count: 0,
              duplicate_copies_count: 0,
              check_version: 'v1',
              existing_document_id: null,
              files: [],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?') && method === 'GET') {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-upload-linked/reference' && method === 'DELETE') {
          return new Response(
            JSON.stringify({
              status: 'unlinked',
              message: "Removed this paper's link to AGRKB:101000000055784.",
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      useDocumentMock.mockReturnValue({
        data: linkedUpload,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: refetchMock,
      });

      try {
        render(
          <QueryClientProvider client={queryClient}>
            <DocumentDetailsDialog
              open
              documentId="doc-upload-linked"
              onClose={vi.fn()}
              onRefreshRequested={onRefreshRequested}
            />
          </QueryClientProvider>,
        );

        const sourceSection = screen.getByTestId('document-details-source-section');
        const unlinkButton = await within(sourceSection).findByRole('button', { name: 'Unlink' });
        expect(unlinkButton).toHaveStyle({ whiteSpace: 'nowrap', flexShrink: '0' });
        expect(within(sourceSection).getByText('Uploaded PDF')).toBeInTheDocument();
        expect(within(sourceSection).getByText('ABC Reference')).toBeInTheDocument();
        expect(within(sourceSection).getByText('AGRKB:101000000055784')).toBeInTheDocument();
        expect(within(sourceSection).getByText('Canonical ABC Paper Title')).toBeInTheDocument();
        expect(within(sourceSection).getByText('PMID: 23970418 · DOI: 10.1234/example')).toBeInTheDocument();

        await user.click(unlinkButton);
        const unlinkDialog = await screen.findByRole('dialog', { name: 'Unlink this paper?' });
        expect(within(unlinkDialog).getByText(/AGRKB:101000000055784/)).toBeInTheDocument();
        await user.click(within(unlinkDialog).getByRole('button', { name: 'Unlink this paper' }));

        await waitFor(() => {
          expect(screen.queryByRole('dialog', { name: 'Unlink this paper?' })).not.toBeInTheDocument();
        });
        expect(refetchMock).toHaveBeenCalledWith({ throwOnError: true });
        expect(onRefreshRequested).toHaveBeenCalledTimes(1);
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['documents'] });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ['document', 'doc-upload-linked'],
          refetchType: 'none',
        });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-workspace'] });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-session-list'] });
        expect(cancelSpy).toHaveBeenCalledWith({ queryKey: ['paper-source-files', 'doc-upload-linked'] });
        expect(removeSpy).toHaveBeenCalledWith({ queryKey: ['paper-source-files', 'doc-upload-linked'] });
      } finally {
        invalidateSpy.mockRestore();
        cancelSpy.mockRestore();
        removeSpy.mockRestore();
      }
    });

    it('lists ABC supplements on a curator-linked uploaded PDF and warns on unlink when ABC supplements are attached', async () => {
      const user = userEvent.setup();
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

      const linkedWithSupplements = normalizeDocumentDetailResponse({
        document_id: 'doc-linked-supps',
        job_id: null,
        user_id: 5,
        filename: 'private-upload.pdf',
        title: 'Private Upload Study',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 14,
        ready_file_count: 2,
        error_message: null,
        source_provenance: null,
        reference_link: {
          provider: 'abc_literature',
          reference_curie: 'AGRKB:101000000055784',
          reference_source: 'curator_link',
          reference_title: 'Canonical ABC Paper Title',
          external_ids: { pmid: '23970418' },
          linked_at: '2026-12-03T12:00:00Z',
          provider_supplement_count: 1,
        },
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url === '/api/weaviate/documents/source-provider' && method === 'GET') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/pdf-viewer/documents/doc-linked-supps/files' && method === 'GET') {
          return new Response(
            JSON.stringify({
              document_id: 'doc-linked-supps',
              files: [
                {
                  file_id: 'file-main',
                  role: 'main',
                  display_name: 'private-upload.pdf',
                  display_mode: 'local_pdf',
                  status: 'ready',
                  tab_order: 0,
                  page_count: 8,
                  content_url: '/api/pdf-viewer/documents/doc-linked-supps/files/file-main/content',
                  download_url: '/api/weaviate/documents/doc-linked-supps/files/file-main/download',
                  text_url: null,
                },
                {
                  file_id: 'file-supp-1',
                  role: 'supplement',
                  display_name: 'Table_S1.xlsx',
                  display_mode: 'text',
                  status: 'ready',
                  tab_order: 1,
                  page_count: null,
                  content_url: null,
                  download_url: '/api/weaviate/documents/doc-linked-supps/files/file-supp-1/download',
                  text_url: '/api/pdf-viewer/documents/doc-linked-supps/files/file-supp-1/text',
                },
              ],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url === '/api/weaviate/documents/doc-linked-supps/source-files' && method === 'GET') {
          return new Response(
            JSON.stringify({
              provider: 'abc_literature',
              reference_id: '55',
              reference_curie: 'AGRKB:101000000055784',
              main_status: 'ready',
              not_shown_count: 0,
              duplicate_copies_count: 0,
              check_version: 'v1',
              existing_document_id: null,
              files: [
                {
                  provider_file_id: '20',
                  converted_text_id: '21',
                  display_name: 'Table_S1.xlsx',
                  file_role: 'supplement',
                  md5: 'aaaa',
                  converted_md5: 'bbbb',
                  format: 'xlsx',
                  category: 'convertible',
                  status: 'ready',
                  in_this_paper: true,
                  tickable: false,
                  not_tickable_reason: 'already_in_paper',
                  last_provider_observation: null,
                  check: {
                    status: 'passed',
                    reason: null,
                    measured_value: null,
                    limit_value: null,
                    few_characters_count: null,
                  },
                },
                {
                  provider_file_id: '30',
                  converted_text_id: '31',
                  display_name: 'Table_S2.xlsx',
                  file_role: 'supplement',
                  md5: 'cccc',
                  converted_md5: 'dddd',
                  format: 'xlsx',
                  category: 'convertible',
                  status: 'ready',
                  in_this_paper: false,
                  tickable: true,
                  not_tickable_reason: null,
                  last_provider_observation: null,
                  check: {
                    status: 'passed',
                    reason: null,
                    measured_value: null,
                    limit_value: null,
                    few_characters_count: null,
                  },
                },
              ],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?') && method === 'GET') {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-linked-supps/reference' && method === 'DELETE') {
          return new Response(
            JSON.stringify({
              status: 'unlinked',
              message: "Removed this paper's link to AGRKB:101000000055784.",
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      const refetchMock = vi.fn().mockResolvedValue({ data: linkedWithSupplements });
      useDocumentMock.mockReturnValue({
        data: linkedWithSupplements,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: refetchMock,
      });

      render(
        <QueryClientProvider client={queryClient}>
          <DocumentDetailsDialog
            open
            documentId="doc-linked-supps"
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      // Files section lists ABC supplements for the curator-linked uploaded PDF.
      const filesSection = screen.getByTestId('document-details-files-section');
      expect(await within(filesSection).findByText('Also in ABC Literature')).toBeInTheDocument();
      expect(await within(filesSection).findByRole('checkbox', { name: 'Table_S2.xlsx' })).toBeInTheDocument();

      // Unlink shows the explicit warning about attached ABC supplements and does NOT block unlink.
      const sourceSection = screen.getByTestId('document-details-source-section');
      await user.click(await within(sourceSection).findByRole('button', { name: 'Unlink' }));
      const unlinkDialog = await screen.findByRole('dialog', { name: 'Unlink this paper?' });
      expect(within(unlinkDialog).getByTestId('unlink-provider-supplements-warning')).toHaveTextContent(
        '1 supplemental file from ABC Literature is attached to this paper. It will stay on this paper after unlinking unless you remove it manually.',
      );
      await user.click(within(unlinkDialog).getByRole('button', { name: 'Unlink this paper' }));
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Unlink this paper?' })).not.toBeInTheDocument();
      });
    });

    it('scopes source-files cache by reference CURIE so relinking never shows the previous reference files', async () => {
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      let resolveSecondListing!: (response: Response) => void;
      let listingCalls = 0;

      const makeLinkedDoc = (curie: string) =>
        normalizeDocumentDetailResponse({
          document_id: 'doc-relink-scope',
          job_id: null,
          user_id: 5,
          filename: 'upload.pdf',
          title: 'Relink Test Paper',
          status: 'COMPLETED',
          upload_timestamp: '2026-12-01T00:00:00Z',
          processing_started_at: null,
          processing_completed_at: null,
          file_size_bytes: 2048,
          weaviate_tenant: 'tenant-user-1',
          chunk_count: 8,
          ready_file_count: 1,
          error_message: null,
          source_provenance: null,
          reference_link: {
            provider: 'abc_literature',
            reference_curie: curie,
            reference_source: 'curator_link',
            reference_title: `Title for ${curie}`,
            external_ids: null,
            linked_at: '2026-12-03T12:00:00Z',
            provider_supplement_count: 0,
          },
        });

      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/weaviate/documents/source-provider') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/pdf-viewer/documents/doc-relink-scope/files') {
          return new Response(JSON.stringify({ document_id: 'doc-relink-scope', files: [] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?')) {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-relink-scope/source-files') {
          listingCalls += 1;
          if (listingCalls === 1) {
            return new Response(
              JSON.stringify({
                provider: 'abc_literature',
                reference_id: '101',
                reference_curie: 'AGRKB:AAA',
                main_status: 'ready',
                not_shown_count: 0,
                duplicate_copies_count: 0,
                check_version: 'v1',
                existing_document_id: null,
                files: [
                  {
                    provider_file_id: '20',
                    converted_text_id: '21',
                    display_name: 'Old_Ref_A_Table.xlsx',
                    file_role: 'supplement',
                    md5: 'aaaa',
                    converted_md5: 'bbbb',
                    format: 'xlsx',
                    category: 'convertible',
                    status: 'ready',
                    in_this_paper: false,
                    tickable: true,
                    not_tickable_reason: null,
                    last_provider_observation: null,
                    check: {
                      status: 'passed',
                      reason: null,
                      measured_value: null,
                      limit_value: null,
                      few_characters_count: null,
                    },
                  },
                ],
              }),
              { status: 200, headers: { 'Content-Type': 'application/json' } },
            );
          }
          return await new Promise<Response>((resolve) => {
            resolveSecondListing = resolve;
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      const docA = makeLinkedDoc('AGRKB:AAA');
      const docB = makeLinkedDoc('AGRKB:BBB');
      useDocumentMock.mockReturnValue({
        data: docA,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn().mockResolvedValue({ data: docA }),
      });

      const { rerender } = render(
        <QueryClientProvider client={queryClient}>
          <DocumentDetailsDialog open documentId="doc-relink-scope" onClose={vi.fn()} />
        </QueryClientProvider>,
      );

      expect(await screen.findByText('Old_Ref_A_Table.xlsx')).toBeInTheDocument();

      // Simulate relinking in another tab to AGRKB:BBB while Details re-renders with updated metadata.
      useDocumentMock.mockReturnValue({
        data: docB,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn().mockResolvedValue({ data: docB }),
      });
      rerender(
        <QueryClientProvider client={queryClient}>
          <DocumentDetailsDialog open documentId="doc-relink-scope" onClose={vi.fn()} />
        </QueryClientProvider>,
      );

      // Must show loading for AGRKB:BBB, NOT Old_Ref_A_Table.xlsx from AGRKB:AAA's cache.
      expect(await screen.findByText("Checking ABC Literature for this paper's files...")).toBeInTheDocument();
      expect(screen.queryByText('Old_Ref_A_Table.xlsx')).not.toBeInTheDocument();

      resolveSecondListing(
        new Response(
          JSON.stringify({
            provider: 'abc_literature',
            reference_id: '202',
            reference_curie: 'AGRKB:BBB',
            main_status: 'ready',
            not_shown_count: 0,
            duplicate_copies_count: 0,
            check_version: 'v1',
            existing_document_id: null,
            files: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      expect(await screen.findByText('ABC Literature has no other files for this paper.')).toBeInTheDocument();
    });

    it('uses neutral Reference label when referenceLink.provider does not match the active provider config', async () => {
      const mismatchedLinkedUpload = normalizeDocumentDetailResponse({
        document_id: 'doc-upload-other-provider',
        job_id: null,
        user_id: 5,
        filename: 'other-provider.pdf',
        title: 'Other Provider Study',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 8,
        error_message: null,
        source_provenance: null,
        reference_link: {
          provider: 'other_literature_source',
          reference_curie: 'OTHER:999',
          reference_source: 'curator_link',
          reference_title: 'External Paper',
          external_ids: { pmid: '11111111' },
          linked_at: '2026-12-03T12:00:00Z',
        },
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/weaviate/documents/source-provider') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/pdf-viewer/documents/doc-upload-other-provider/files') {
          return new Response(JSON.stringify({ document_id: 'doc-upload-other-provider', files: [] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?')) {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      useDocumentMock.mockReturnValue({
        data: mismatchedLinkedUpload,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(<DocumentDetailsDialog open documentId="doc-upload-other-provider" onClose={vi.fn()} />);

      const sourceSection = screen.getByTestId('document-details-source-section');
      await within(sourceSection).findByRole('button', { name: 'Unlink' });
      expect(within(sourceSection).getByText('Reference')).toBeInTheDocument();
      expect(within(sourceSection).queryByText('ABC Reference')).not.toBeInTheDocument();
    });

    it('resets open Link modal state when switching documentId with an in-flight or resolved lookup', async () => {
      const user = userEvent.setup();
      let resolveFindPaperA!: (response: Response) => void;

      const docA = normalizeDocumentDetailResponse({
        document_id: 'doc-switch-a',
        job_id: null,
        user_id: 5,
        filename: 'paper-a.pdf',
        title: 'Paper A',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 8,
        error_message: null,
        source_provenance: null,
        reference_link: null,
      });
      const docB = normalizeDocumentDetailResponse({
        document_id: 'doc-switch-b',
        job_id: null,
        user_id: 5,
        filename: 'paper-b.pdf',
        title: 'Paper B',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 8,
        error_message: null,
        source_provenance: null,
        reference_link: null,
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url === '/api/weaviate/documents/source-provider') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.endsWith('/files')) {
          return new Response(JSON.stringify({ document_id: 'doc', files: [] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?')) {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-switch-a/reference/find' && method === 'POST') {
          return new Promise<Response>((resolve) => {
            resolveFindPaperA = resolve;
          });
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      useDocumentMock.mockImplementation((id: string) => ({
        data: id === 'doc-switch-b' ? docB : docA,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      }));

      const view = render(<DocumentDetailsDialog open documentId="doc-switch-a" onClose={vi.fn()} />);

      const linkButtonA = await within(screen.getByTestId('document-details-source-section'))
        .findByRole('button', { name: 'Link to ABC' });
      await user.click(linkButtonA);

      const linkDialog = await screen.findByRole('dialog', { name: 'Link to ABC Literature' });
      await user.type(within(linkDialog).getByLabelText('Identifier'), 'PMID:23970418');
      await user.click(within(linkDialog).getByRole('button', { name: 'Find' }));

      // Switch to Paper B while Paper A's Find is still in flight.
      view.rerender(<DocumentDetailsDialog open documentId="doc-switch-b" onClose={vi.fn()} />);

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Link to ABC Literature' })).not.toBeInTheDocument();
      });

      // Resolving Paper A's stale Find must not reopen or mutate Paper B.
      resolveFindPaperA(
        new Response(
          JSON.stringify({
            status: 'found',
            message: 'Found.',
            reference_curie: 'AGRKB:101000000055784',
            reference_title: 'Stale Paper A Match',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Link to ABC Literature' })).not.toBeInTheDocument();
      });
      expect(screen.queryByText('Stale Paper A Match')).not.toBeInTheDocument();
    });

    it('still notifies the Library and invalidates caches when detail refetch rejects after a successful Link', async () => {
      const user = userEvent.setup();
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
      const refetchMock = vi.fn().mockRejectedValue(new Error('Detail GET failed'));
      const onRefreshRequested = vi.fn().mockResolvedValue(undefined);

      const unlinkedUpload = normalizeDocumentDetailResponse({
        document_id: 'doc-refetch-fail',
        job_id: null,
        user_id: 5,
        filename: 'refetch-fail.pdf',
        title: 'Refetch Fail Study',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 8,
        error_message: null,
        source_provenance: null,
        reference_link: null,
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url === '/api/weaviate/documents/source-provider') {
          return new Response(JSON.stringify(abcProviderConfig), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/pdf-viewer/documents/doc-refetch-fail/files') {
          return new Response(JSON.stringify({ document_id: 'doc-refetch-fail', files: [] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?')) {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/doc-refetch-fail/reference/find' && method === 'POST') {
          return new Response(
            JSON.stringify({
              status: 'found',
              message: 'Found.',
              reference_curie: 'AGRKB:101000000055784',
              reference_title: 'Canonical Title',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url === '/api/weaviate/documents/doc-refetch-fail/reference' && method === 'PUT') {
          return new Response(
            JSON.stringify({
              status: 'linked',
              message: 'Linked.',
              reference_curie: 'AGRKB:101000000055784',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      useDocumentMock.mockReturnValue({
        data: unlinkedUpload,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: refetchMock,
      });

      try {
        render(
          <QueryClientProvider client={queryClient}>
            <DocumentDetailsDialog
              open
              documentId="doc-refetch-fail"
              onClose={vi.fn()}
              onRefreshRequested={onRefreshRequested}
            />
          </QueryClientProvider>,
        );

        const linkButton = await within(screen.getByTestId('document-details-source-section'))
          .findByRole('button', { name: 'Link to ABC' });
        await user.click(linkButton);

        const linkDialog = await screen.findByRole('dialog', { name: 'Link to ABC Literature' });
        await user.type(within(linkDialog).getByLabelText('Identifier'), 'PMID:23970418');
        await user.click(within(linkDialog).getByRole('button', { name: 'Find' }));
        await within(linkDialog).findByText('Canonical Title');
        await user.click(within(linkDialog).getByRole('button', { name: 'Link this paper' }));

        expect(
          await screen.findByText('Saved, but the screen did not refresh. Reload this page.'),
        ).toBeInTheDocument();
        expect(onRefreshRequested).toHaveBeenCalledTimes(1);
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['documents'] });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ['document', 'doc-refetch-fail'],
          refetchType: 'none',
        });
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['curation-workspace'] });
      } finally {
        invalidateSpy.mockRestore();
      }
    });

    it('shows Not available instead of duplicating FBrf when an imported paper lacks referenceCurie and referenceId', () => {
      const sparseAbcDoc = normalizeDocumentDetailResponse({
        document_id: 'doc-abc-no-curie',
        job_id: null,
        user_id: 5,
        filename: 'abc-no-curie.pdf',
        title: 'ABC Imported Without Curie',
        status: 'COMPLETED',
        upload_timestamp: '2026-12-01T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: 2048,
        weaviate_tenant: 'tenant-user-1',
        chunk_count: 10,
        error_message: null,
        source_provenance: {
          provider: 'abc_literature',
          provider_metadata: {
            display_label: 'ABC Literature',
            short_label: 'ABC',
            reference_label_priority: ['external_ids.fbrf', 'reference_curie', 'external_ids.pmid'],
          },
          reference_id: null,
          reference_curie: null,
          external_ids: { fbrf: 'FBrf0123456', pmid: '23970418' },
          import_status: 'imported',
        },
        reference_link: null,
      });

      useDocumentMock.mockReturnValue({
        data: sparseAbcDoc,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(<DocumentDetailsDialog open documentId="doc-abc-no-curie" onClose={vi.fn()} />);

      const sourceSection = screen.getByTestId('document-details-source-section');
      expect(within(sourceSection).getByText('ABC Reference')).toBeInTheDocument();
      expect(within(sourceSection).getByText('Not available')).toBeInTheDocument();
      expect(within(sourceSection).queryByText(/^FBRF: FBrf0123456$/)).not.toBeInTheDocument();
      expect(within(sourceSection).getByText('FBRF: FBrf0123456 · PMID: 23970418')).toBeInTheDocument();
    });

    it('refreshes standalone DocumentDetailsDialog when another tab broadcasts a reference change for the same document', async () => {
      const channels = new Set<FakeBroadcastChannel>();
      class FakeBroadcastChannel {
        readonly name: string;
        private listeners = new Set<(event: MessageEvent<unknown>) => void>();

        constructor(name: string) {
          this.name = name;
          channels.add(this);
        }

        addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
          if (type === 'message') {
            this.listeners.add(listener);
          }
        }

        removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
          if (type === 'message') {
            this.listeners.delete(listener);
          }
        }

        postMessage(data: unknown) {
          for (const target of channels) {
            if (target !== this && target.name === this.name) {
              for (const listener of target.listeners) {
                listener({ data } as MessageEvent<unknown>);
              }
            }
          }
        }

        close() {
          channels.delete(this);
        }
      }

      vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
      const refetchMock = vi.fn().mockResolvedValue(undefined);

      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: refetchMock,
      });

      try {
        render(
          <QueryClientProvider client={queryClient}>
            <DocumentDetailsDialog open documentId="doc-provider" onClose={vi.fn()} />
          </QueryClientProvider>,
        );

        const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference');
        remoteChannel.postMessage({
          type: 'document-reference-changed',
          documentId: 'other-doc',
          senderId: 'other-tab-id',
        });
        expect(refetchMock).not.toHaveBeenCalled();

        remoteChannel.postMessage({
          type: 'document-reference-changed',
          documentId: 'doc-provider',
          senderId: 'other-tab-id',
        });
        remoteChannel.close();

        await waitFor(() => {
          expect(refetchMock).toHaveBeenCalledTimes(1);
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ['document', 'doc-provider'],
          refetchType: 'none',
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ['paper-upload-options', 'doc-provider'],
        });
      } finally {
        invalidateSpy.mockRestore();
      }
    });

    it('opens the Upload supplemental file dialog from Files with the paper title', async () => {
      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/pdf-viewer/documents/doc-provider/files') {
          return new Response(
            JSON.stringify({
              document_id: 'doc-provider',
              files: [
                {
                  file_id: 'main-1',
                  role: 'main',
                  display_name: 'provider.pdf',
                  display_mode: 'local_pdf',
                  status: 'ready',
                  tab_order: 0,
                  page_count: 2,
                  content_url: '/api/pdf-viewer/documents/doc-provider/files/main-1/content',
                  download_url: '/api/weaviate/documents/doc-provider/files/main-1/download',
                  text_url: null,
                },
              ],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url === '/api/weaviate/documents/doc-provider/source-files') {
          return new Response(
            JSON.stringify({
              document_id: 'doc-provider',
              reference_curie: 'ARCHIVE:101',
              files: [],
              not_shown_count: 0,
              duplicate_copies_count: 0,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?')) {
          return new Response(
            JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url === '/api/weaviate/documents/doc-provider/files/upload-options') {
          return new Response(
            JSON.stringify({
              document_id: 'doc-provider',
              can_upload: true,
              upload_disabled_reason: null,
              allowed_extensions: ['.pdf', '.xlsx', '.docx', '.csv', '.tsv', '.txt', '.md'],
              rejected_legacy_extensions: ['.xls', '.doc'],
              max_files_per_paper: 20,
              current_file_count: 1,
              remaining_file_slots: 19,
              max_pdf_bytes: 52_428_800,
              max_upload_bytes: 20_971_520,
              provider_upload: {
                supported: true,
                available: true,
                provider: 'archive_gateway',
                provider_short_label: 'GA',
                provider_display_label: 'Genome Archive',
                reference_curie: 'ARCHIVE:101',
                reference_source: 'imported',
                eligible_groups: ['GROUP_A'],
                default_group: 'GROUP_A',
                default_checked: true,
                unavailable_reason: null,
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);
      useDocumentMock.mockReturnValue({
        data: providerDocument,
        isLoading: false,
        isFetching: false,
        error: null,
        refetch: vi.fn(),
      });

      render(<DocumentDetailsDialog open documentId="doc-provider" onClose={vi.fn()} />);

      const filesSection = screen.getByTestId('document-details-files-section');
      const uploadButton = await within(filesSection).findByRole('button', { name: 'Upload file' });
      await userEvent.click(uploadButton);

      const uploadDialog = await screen.findByRole('dialog', { name: 'Upload supplemental file' });
      expect(within(uploadDialog).getByText('provider.pdf')).toBeInTheDocument();
      expect(
        await within(uploadDialog).findByRole('checkbox', { name: 'Also save to GA (GROUP_A)' }),
      ).toBeChecked();
    });
  });
});
