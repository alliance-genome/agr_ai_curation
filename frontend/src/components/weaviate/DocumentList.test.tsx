import { beforeEach, describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, userEvent, waitFor, within } from '../../test/test-utils';
import DocumentList from './DocumentList';
import { normalizeDocumentListResponse, type DocumentSummary } from '../../services/weaviate';
import {
  DOCUMENT_LOADING_STORAGE_KEY,
  DOCUMENT_LOAD_START_EVENT,
} from '../../features/documents/documentLoadEvents';
import {
  DOCUMENT_TABLE_PREFERENCES_VERSION,
  getDocumentTablePreferencesStorageKey,
} from '../../features/documents/documentTablePreferences';

const refetchHealthMock = vi.fn();
const emitGlobalToastMock = vi.fn();
const openCurationWorkspaceMock = vi.fn();
const useAuthMock = vi.fn(() => ({ user: { uid: 'user-1' } }));
const usePdfExtractionHealthMock = vi.fn((_options?: unknown) => ({
  data: {
    status: 'healthy',
    last_checked: '2026-03-05T00:00:00Z',
  },
  isLoading: false,
  isError: false,
  isFetching: false,
  refetch: refetchHealthMock,
}));

const createTestDocument = (overrides: Partial<DocumentSummary> = {}): DocumentSummary => ({
  id: '1',
  filename: 'test-document.pdf',
  fileSize: 1024000,
  creationDate: '2024-01-01T00:00:00.000Z',
  processingStatus: 'completed',
  embeddingStatus: 'completed',
  chunkCount: 10,
  vectorCount: 100,
  ...overrides,
});

vi.mock('../../lib/globalNotifications', () => ({
  emitGlobalToast: (detail: unknown) => emitGlobalToastMock(detail),
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => useAuthMock(),
}));

vi.mock('@/features/curation/navigation/openCurationWorkspace', async () => {
  const actual = await vi.importActual<typeof import('@/features/curation/navigation/openCurationWorkspace')>(
    '@/features/curation/navigation/openCurationWorkspace',
  );

  return {
    ...actual,
    openCurationWorkspace: (options: unknown) => openCurationWorkspaceMock(options),
  };
});

vi.mock('../../services/weaviate', async () => {
  const actual = await vi.importActual<typeof import('../../services/weaviate')>('../../services/weaviate');
  return {
    ...actual,
    usePdfExtractionHealth: (options: unknown) => usePdfExtractionHealthMock(options),
  };
});

const mockNavigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

describe('DocumentList', () => {
  const defaultProps = {
    documents: [
      createTestDocument({ id: '1', filename: 'doc1.pdf' }),
      createTestDocument({ id: '2', filename: 'doc2.pdf', embeddingStatus: 'processing' }),
      createTestDocument({ id: '3', filename: 'doc3.pdf', embeddingStatus: 'failed' }),
    ],
    loading: false,
    totalCount: 3,
    onDelete: vi.fn(),
    onReembed: vi.fn(),
    onRefresh: vi.fn(),
  };

  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    refetchHealthMock.mockReset();
    usePdfExtractionHealthMock.mockClear();
    emitGlobalToastMock.mockReset();
    openCurationWorkspaceMock.mockReset();
    useAuthMock.mockReturnValue({ user: { uid: 'user-1' } });
  });

  it('restores user-scoped column visibility and order after remount', () => {
    const firstRender = render(<DocumentList {...defaultProps} />);

    fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Show Status column' }));
    fireEvent.click(screen.getByRole('button', { name: 'Move Source & Files column earlier' }));
    firstRender.unmount();

    render(<DocumentList {...defaultProps} />);

    expect(screen.queryByRole('columnheader', { name: /^Status/ })).not.toBeInTheDocument();
    const headers = screen.getAllByRole('columnheader');
    expect(headers[0]).toHaveTextContent('Source & Files');
  });

  it('supports keyboard column reordering from the layout popover', async () => {
    const user = userEvent.setup();
    render(<DocumentList {...defaultProps} />);

    await user.click(screen.getByRole('button', { name: 'Table layout' }));

    const paperCheckbox = screen.getByRole('checkbox', { name: 'Show Paper column' });
    expect(paperCheckbox).toHaveFocus();

    await user.tab();
    const moveLaterButton = screen.getByRole('button', { name: 'Move Paper column later' });
    expect(moveLaterButton).toHaveFocus();
    await user.keyboard('{Enter}');
    await user.keyboard('{Escape}');

    expect(screen.getAllByRole('columnheader')[0]).toHaveTextContent('Source & Files');
  });

  it('persists header drag ordering across remounts', () => {
    const firstRender = render(<DocumentList {...defaultProps} />);
    const paperDragHandle = screen.getByLabelText('Drag Paper column');
    const statusHeader = screen.getByRole('columnheader', { name: /^Status/ });
    const dataTransfer = {
      effectAllowed: 'none',
      setData: vi.fn(),
      getData: vi.fn(() => 'filename'),
    };

    fireEvent.dragStart(paperDragHandle, { dataTransfer });
    fireEvent.dragOver(statusHeader, { dataTransfer });
    fireEvent.drop(statusHeader, { dataTransfer });

    expect(screen.getAllByRole('columnheader')[0]).toHaveTextContent('Source & Files');
    firstRender.unmount();
    render(<DocumentList {...defaultProps} />);
    expect(screen.getAllByRole('columnheader')[0]).toHaveTextContent('Source & Files');
  });

  it('persists keyboard column resizing across remounts', () => {
    const firstRender = render(<DocumentList {...defaultProps} />);
    const resizeHandle = screen.getByRole('separator', { name: 'Resize Paper column' });
    expect(resizeHandle).toHaveAttribute('aria-valuenow', '380');

    fireEvent.keyDown(resizeHandle, { key: 'ArrowRight' });

    expect(screen.getByRole('separator', { name: 'Resize Paper column' }))
      .toHaveAttribute('aria-valuenow', '390');
    firstRender.unmount();
    render(<DocumentList {...defaultProps} />);
    expect(screen.getByRole('separator', { name: 'Resize Paper column' }))
      .toHaveAttribute('aria-valuenow', '390');
  });

  it('keeps pointer resizing separate from native header dragging', async () => {
    const firstRender = render(<DocumentList {...defaultProps} />);
    const resizeHandle = screen.getByRole('separator', { name: 'Resize Paper column' });

    expect(resizeHandle.closest('[draggable="true"]')).toBeNull();
    fireEvent.mouseDown(resizeHandle, { clientX: 380, button: 0 });
    fireEvent.mouseMove(document, { clientX: 420 });
    fireEvent.mouseUp(document, { clientX: 420 });

    await waitFor(() => {
      expect(screen.getByRole('separator', { name: 'Resize Paper column' }))
        .toHaveAttribute('aria-valuenow', '420');
    });
    firstRender.unmount();
    render(<DocumentList {...defaultProps} />);
    expect(screen.getByRole('separator', { name: 'Resize Paper column' }))
      .toHaveAttribute('aria-valuenow', '420');
  });

  it('persists compact row density across remounts', () => {
    const firstRender = render(<DocumentList {...defaultProps} />);
    fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));
    fireEvent.click(screen.getByRole('button', { name: 'Compact row density' }));
    expect(screen.getByRole('button', { name: 'Compact row density' })).toHaveAttribute('aria-pressed', 'true');

    firstRender.unmount();
    render(<DocumentList {...defaultProps} />);
    fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));
    expect(screen.getByRole('button', { name: 'Compact row density' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('does not toggle visibility when a disabled boundary control is clicked', () => {
    render(<DocumentList {...defaultProps} />);
    fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));

    const paperCheckbox = screen.getByRole('checkbox', { name: 'Show Paper column' });
    const disabledMoveButton = screen.getByRole('button', {
      name: 'Move Paper column earlier',
    });
    expect(disabledMoveButton).toBeDisabled();

    fireEvent.click(disabledMoveButton.parentElement as HTMLElement);

    expect(paperCheckbox).toBeChecked();
    fireEvent.keyDown(screen.getByRole('presentation'), { key: 'Escape' });
    expect(screen.getByRole('columnheader', { name: /^Paper/ })).toBeInTheDocument();
  });

  it('keeps table preferences isolated by authenticated user', () => {
    localStorage.setItem(
      getDocumentTablePreferencesStorageKey('user-1'),
      JSON.stringify({
        version: DOCUMENT_TABLE_PREFERENCES_VERSION,
        columnVisibilityModel: { processingStatus: false },
        columnOrder: ['processingStatus', 'filename'],
      }),
    );
    useAuthMock.mockReturnValue({ user: { uid: 'user-2' } });

    render(<DocumentList {...defaultProps} />);

    expect(screen.getByRole('columnheader', { name: /^Status/ })).toBeInTheDocument();
    expect(screen.getAllByRole('columnheader')[0]).toHaveTextContent('Paper');
  });

  it('resets the persisted table layout to current defaults', () => {
    const firstRender = render(<DocumentList {...defaultProps} />);
    fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Show Status column' }));
    fireEvent.keyDown(screen.getByRole('presentation'), { key: 'Escape' });

    const resetButton = screen.getByRole('button', { name: 'Reset table layout' });
    expect(resetButton).toBeEnabled();
    fireEvent.click(resetButton);

    expect(screen.getByRole('columnheader', { name: /^Status/ })).toBeInTheDocument();
    expect(resetButton).toBeDisabled();
    expect(localStorage.getItem(getDocumentTablePreferencesStorageKey('user-1'))).toBeNull();

    firstRender.unmount();
    render(<DocumentList {...defaultProps} />);
    expect(screen.getByRole('columnheader', { name: /^Status/ })).toBeInTheDocument();
  });

  it('renders a 5-column full-width table without forced horizontal overflow when checkboxSelection is enabled', () => {
    render(<DocumentList {...defaultProps} checkboxSelection={true} />);

    const table = screen.getByRole('table', { name: 'Documents table' });
    expect(table).toHaveStyle({ width: '100%' });

    const headers = screen.getAllByRole('columnheader');
    expect(headers).toHaveLength(5);
    expect(screen.getByRole('columnheader', { name: 'Paper' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Source & Files' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Status' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Updated & Actions' })).toBeInTheDocument();

    expect(screen.getByText('doc1.pdf')).toBeInTheDocument();
    expect(screen.getByText('doc2.pdf')).toBeInTheDocument();
    expect(screen.getByText('doc3.pdf')).toBeInTheDocument();
  });

  it('shows title on line 1 and referenceLabel with filename on line 2 in the Paper column', () => {
    const docs = [
      createTestDocument({
        id: 'titled-doc',
        title: 'Wing Development in Drosophila',
        filename: 'wing-dev.pdf',
        sourceProvenance: {
          provider: 'abc_literature',
          providerMetadata: {
            displayLabel: 'ABC Literature',
            shortLabel: 'ABC',
            referenceLabelPriority: ['external_ids.pmid', 'reference_curie'],
          },
          referenceCurie: 'AGRKB:101000000055784',
          externalIds: { pmid: '23970418' },
          importStatus: 'imported',
        },
        ready_file_count: 2,
      }),
    ];

    render(<DocumentList {...defaultProps} documents={docs} totalCount={1} />);

    expect(screen.getByText('Wing Development in Drosophila')).toBeInTheDocument();
    expect(screen.getByText('PMID: 23970418 · wing-dev.pdf')).toBeInTheDocument();
    expect(screen.getByText('ABC · Main + 1 supp')).toBeInTheDocument();
  });

  it('shows durable failed processing state and error instead of stale pending embedding state', async () => {
    const user = userEvent.setup();
    const failedDocument = createTestDocument({
      id: 'failed-provider-document',
      filename: 'provider-paper.pdf',
      processingStatus: 'failed',
      embeddingStatus: 'pending',
      errorMessage: 'S07: line 170: Table has no separator line',
    });

    render(<DocumentList {...defaultProps} documents={[failedDocument]} totalCount={1} />);

    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(screen.queryByText('Pending')).not.toBeInTheDocument();
    expect(screen.getByText('S07: line 170: Table has no separator line')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'More actions for provider-paper.pdf' }));
    const deleteMenuItem = screen.getByRole('menuitem', { name: 'Delete' });
    expect(deleteMenuItem).not.toHaveAttribute('aria-disabled', 'true');
  });

  it('keeps an embedding failure visible after document processing completed', () => {
    const failedEmbeddingDocument = createTestDocument({
      id: 'failed-embedding-document',
      processingStatus: 'completed',
      embeddingStatus: 'failed',
    });

    render(<DocumentList {...defaultProps} documents={[failedEmbeddingDocument]} totalCount={1} />);

    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(screen.queryByText('Ready')).not.toBeInTheDocument();
  });

  it('renders generic provider provenance from presentation metadata in Paper and Source & Files columns', () => {
    const docs = [
      createTestDocument({
        id: 'provider-doc',
        filename: 'provider.pdf',
        sourceProvenance: {
          provider: 'archive_gateway',
          providerMetadata: {
            displayLabel: 'Genome Archive',
            referenceLabelPriority: ['external_ids.catalog', 'reference_curie'],
          },
          referenceCurie: 'ARCHIVE:101',
          referenceId: null,
          sourceFileId: 'source-pdf-1',
          pdfArtifactId: 'source-pdf-1',
          convertedArtifactId: 'converted-md-1',
          externalIds: { catalog: 'CAT-123', index: 'secondary' },
          sourceMd5: 'abc123',
          fileClass: 'converted_merged_nxml',
          fileExtension: 'md',
          artifactStatus: 'ready',
          importStatus: 'imported',
          importedAt: null,
          accessScope: 'restricted',
          accessGroupIds: ['GROUP'],
          viewerMode: 'local_pdf',
        },
      }),
      createTestDocument({ id: 'local-doc', filename: 'local.pdf', sourceProvenance: null }),
    ];

    render(<DocumentList {...defaultProps} documents={docs} totalCount={2} />);

    expect(screen.getByRole('columnheader', { name: 'Source & Files' })).toBeInTheDocument();
    expect(screen.getByText('Genome Archive')).toBeInTheDocument();
    expect(screen.getByText('CATALOG: CAT-123')).toBeInTheDocument();
    expect(screen.queryByText('ARCHIVE:101')).not.toBeInTheDocument();
    expect(screen.getByText('Uploaded PDF')).toBeInTheDocument();
  });

  it('distinguishes ABC-imported, Uploaded + Linked to ABC, and Uploaded + Not linked states in Source & Files', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/weaviate/documents/source-provider') {
        return new Response(
          JSON.stringify({
            provider: 'abc_literature',
            import_enabled: true,
            presentation: {
              display_label: 'ABC Literature',
              short_label: 'ABC',
              reference_label_priority: ['external_ids.pmid', 'reference_curie'],
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      throw new Error(`Unexpected fetch: ${String(input)}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    try {
      const docs = [
        createTestDocument({
          id: 'doc-imported',
          filename: 'abc-imported.pdf',
          ready_file_count: 2,
          sourceProvenance: {
            provider: 'abc_literature',
            providerMetadata: {
              displayLabel: 'ABC Literature',
              shortLabel: 'ABC',
              referenceLabelPriority: ['external_ids.pmid', 'reference_curie'],
            },
            referenceCurie: 'AGRKB:101000000055784',
            externalIds: { pmid: '23970418' },
            importStatus: 'imported',
          },
          referenceLink: null,
        }),
        createTestDocument({
          id: 'doc-linked-upload',
          filename: 'linked-upload.pdf',
          sourceProvenance: null,
          referenceLink: {
            provider: 'abc_literature',
            referenceCurie: 'AGRKB:101000000099999',
            referenceSource: 'curator_link',
            referenceTitle: 'Linked Uploaded Paper',
            externalIds: { pmid: '31415926', doi: '10.1234/linked' },
            linkedAt: '2026-12-03T12:00:00Z',
            providerSupplementCount: 0,
          },
        }),
        createTestDocument({
          id: 'doc-unlinked-upload',
          filename: 'unlinked-upload.pdf',
          sourceProvenance: null,
          referenceLink: null,
        }),
      ];

      render(<DocumentList {...defaultProps} documents={docs} totalCount={3} />);

      const importedRow = screen.getByText('abc-imported.pdf').closest('tr') as HTMLElement;
      expect(within(importedRow).getByText('ABC · Main + 1 supp')).toBeInTheDocument();
      expect(within(importedRow).getByText('PMID: 23970418')).toBeInTheDocument();
      expect(within(importedRow).queryByText('Uploaded PDF')).not.toBeInTheDocument();

      const linkedRow = screen.getByText('linked-upload.pdf').closest('tr') as HTMLElement;
      expect(await within(linkedRow).findByText('Uploaded · Linked to ABC')).toBeInTheDocument();
      expect(within(linkedRow).getByText('PMID: 31415926 · AGRKB:101000000099999')).toBeInTheDocument();

      const unlinkedRow = screen.getByText('unlinked-upload.pdf').closest('tr') as HTMLElement;
      expect(within(unlinkedRow).getByText('Uploaded PDF')).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('displays loading state', () => {
    render(<DocumentList {...defaultProps} loading={true} />);

    const progressBar = document.querySelector('.MuiLinearProgress-root');
    expect(progressBar).toBeInTheDocument();
  });

  it('lists a paper without a main file, with no size, beside the others', () => {
    const { documents: [supplementsOnly] } = normalizeDocumentListResponse({
      documents: [{
        document_id: 'no-main',
        user_id: 'user-1',
        filename: 'supplements-only-paper',
        title: null,
        status: 'COMPLETED',
        upload_timestamp: '2026-11-21T00:00:00Z',
        processing_started_at: null,
        processing_completed_at: null,
        file_size_bytes: null,
        weaviate_tenant: 'tenant',
        chunk_count: 3,
        vector_count: 3,
        embedding_status: 'completed',
        error_message: null,
        source_provenance: null,
      }],
      total: 1,
      limit: 20,
      offset: 0,
    } as unknown as Parameters<typeof normalizeDocumentListResponse>[0]);

    render(
      <DocumentList
        {...defaultProps}
        documents={[createTestDocument({ id: '21', fileSize: 1024 }), supplementsOnly]}
      />,
    );

    expect(screen.getByText('supplements-only-paper')).toBeInTheDocument();
  });

  it('displays unified static status pills with semantic tones and chunk/vector counts in tooltip', async () => {
    const user = userEvent.setup();
    render(<DocumentList {...defaultProps} />);

    const readyPill = screen.getByText('Ready');
    const processingPill = screen.getByText('Processing');
    const failedPill = screen.getByText('Failed');

    expect(readyPill).toHaveAttribute('data-status-tone', 'success');
    expect(processingPill).toHaveAttribute('data-status-tone', 'primary');
    expect(failedPill).toHaveAttribute('data-status-tone', 'error');

    await user.hover(readyPill);
    expect(await screen.findByText(/10 chunks · 100 vectors/i)).toBeInTheDocument();
  });

  it('opens document detail dialog from View Details in the row overflow menu', async () => {
    const user = userEvent.setup();
    render(<DocumentList {...defaultProps} />);

    await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
    await user.click(screen.getByRole('menuitem', { name: 'View Details' }));

    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('calls onReembed when Re-embed is selected from the row overflow menu', async () => {
    const user = userEvent.setup();
    render(<DocumentList {...defaultProps} />);

    await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
    await user.click(screen.getByRole('menuitem', { name: 'Re-embed' }));

    expect(defaultProps.onReembed).toHaveBeenCalledWith('1');
  });

  it('opens a confirmation dialog before calling onDelete from the row overflow Delete menu item', async () => {
    const user = userEvent.setup();
    render(<DocumentList {...defaultProps} />);

    await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
    await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

    expect(defaultProps.onDelete).not.toHaveBeenCalled();

    const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
    expect(confirmDialog).toHaveAccessibleDescription(
      '"doc1.pdf" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
    );

    await user.click(within(confirmDialog).getByRole('button', { name: 'Delete paper' }));

    await waitFor(() => {
      expect(defaultProps.onDelete).toHaveBeenCalledTimes(1);
    });
    expect(defaultProps.onDelete).toHaveBeenCalledWith('1');
  });

  describe('paper delete confirmation', () => {
    it('names the paper by display title when set, otherwise filename, and sends no request on Cancel or Escape while restoring focus', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn();
      const documents = [
        createTestDocument({ id: 'titled-doc', filename: 'raw-123.pdf', title: 'Drosophila Wing Morphogenesis' }),
        createTestDocument({ id: 'filename-doc', filename: 'untitled-paper.pdf', title: null }),
      ];

      render(<DocumentList {...defaultProps} documents={documents} totalCount={2} onDelete={onDelete} />);

      const titledMoreButton = screen.getByRole('button', {
        name: 'More actions for Drosophila Wing Morphogenesis',
      });
      await user.click(titledMoreButton);
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

      let confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      expect(confirmDialog).toHaveAccessibleDescription(
        '"Drosophila Wing Morphogenesis" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
      );
      const cancelButton = within(confirmDialog).getByRole('button', { name: 'Cancel' });
      expect(cancelButton).toHaveFocus();

      await user.click(cancelButton);
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).not.toHaveBeenCalled();
      await waitFor(() => {
        expect(titledMoreButton).toHaveFocus();
      });

      const filenameMoreButton = screen.getByRole('button', {
        name: 'More actions for untitled-paper.pdf',
      });
      await user.click(filenameMoreButton);
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

      confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      expect(confirmDialog).toHaveAccessibleDescription(
        '"untitled-paper.pdf" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
      );
      expect(within(confirmDialog).getByRole('button', { name: 'Cancel' })).toHaveFocus();

      await user.keyboard('{Escape}');
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).not.toHaveBeenCalled();
      await waitFor(() => {
        expect(filenameMoreButton).toHaveFocus();
      });
    });

    it('locks the confirm dialog while deletion is in flight and prevents double submit', async () => {
      const user = userEvent.setup();
      let resolveDelete!: () => void;
      const onDelete = vi.fn(
        () =>
          new Promise<void>((resolve) => {
            resolveDelete = resolve;
          }),
      );

      render(<DocumentList {...defaultProps} onDelete={onDelete} />);

      await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });

      // Rapid double-click on confirm in the same tick must still send exactly one request.
      fireEvent.click(confirmButton);
      fireEvent.click(confirmButton);

      expect(onDelete).toHaveBeenCalledTimes(1);
      expect(onDelete).toHaveBeenCalledWith('1');

      const deletingButton = await within(confirmDialog).findByRole('button', { name: 'Deleting…' });
      expect(deletingButton).toBeDisabled();
      expect(within(confirmDialog).getByRole('button', { name: 'Cancel' })).toBeDisabled();

      // Escape and backdrop clicks cannot dismiss the dialog while deletion is in flight.
      await user.keyboard('{Escape}');
      const backdrop = document.querySelector('.MuiBackdrop-root') as HTMLElement | null;
      expect(backdrop).not.toBeNull();
      fireEvent.click(backdrop as HTMLElement);
      expect(screen.getByRole('dialog', { name: 'Delete this paper?' })).toBeInTheDocument();
      expect(onDelete).toHaveBeenCalledTimes(1);

      resolveDelete();
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
    });

    it('re-enables controls, surfaces the error, and restores focus when row deletion fails', async () => {
      const user = userEvent.setup();
      let rejectDelete!: (error: Error) => void;
      const onDelete = vi.fn(
        () =>
          new Promise<void>((_resolve, reject) => {
            rejectDelete = reject;
          }),
      );

      render(<DocumentList {...defaultProps} onDelete={onDelete} />);

      const moreButton = screen.getByRole('button', { name: 'More actions for doc1.pdf' });
      await user.click(moreButton);
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      await user.click(within(confirmDialog).getByRole('button', { name: 'Delete paper' }));

      expect(await within(confirmDialog).findByRole('button', { name: 'Deleting…' })).toBeDisabled();

      rejectDelete(new Error('Paper deletion blocked by active job'));

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(
        screen.getByText('Paper deletion blocked by active job').closest('[role="alert"]'),
      ).toBeInTheDocument();
      await waitFor(() => {
        expect(moreButton).toHaveFocus();
      });
    });

    it('sends only one delete request on a double-click even if the first attempt rejects immediately', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn().mockRejectedValue(new Error('Conflict: paper is locked'));

      render(<DocumentList {...defaultProps} onDelete={onDelete} />);

      await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });

      await user.dblClick(confirmButton);

      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      expect(onDelete).toHaveBeenCalledTimes(1);
      expect(
        screen.getByText('Conflict: paper is locked').closest('[role="alert"]'),
      ).toBeInTheDocument();
    });

    it('restores focus to the row overflow trigger after dismissal even when the Library documents refresh while the dialog is open', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn();
      const initialDocuments = [
        createTestDocument({ id: '1', filename: 'doc1.pdf', title: 'Refreshed Paper' }),
        createTestDocument({ id: '2', filename: 'doc2.pdf' }),
      ];

      const view = render(
        <DocumentList {...defaultProps} documents={initialDocuments} totalCount={2} onDelete={onDelete} />,
      );

      const moreButton = screen.getByRole('button', { name: 'More actions for Refreshed Paper' });
      await user.click(moreButton);
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));
      expect(screen.getByRole('dialog', { name: 'Delete this paper?' })).toBeInTheDocument();

      const refreshedDocuments = [
        createTestDocument({ id: '1', filename: 'doc1.pdf', title: 'Refreshed Paper' }),
        createTestDocument({ id: '2', filename: 'doc2.pdf' }),
      ];
      view.rerender(
        <DocumentList {...defaultProps} documents={refreshedDocuments} totalCount={2} onDelete={onDelete} />,
      );

      await user.keyboard('{Escape}');
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
      });
      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'More actions for Refreshed Paper' })).toHaveFocus();
      });
      expect(onDelete).not.toHaveBeenCalled();
    });

    it('disables confirmation while keeping Cancel available if a refresh marks the paper busy', async () => {
      const user = userEvent.setup();
      const onDelete = vi.fn();
      const idleDocuments = [
        createTestDocument({ id: '1', filename: 'doc1.pdf', title: 'Busy Transition Paper' }),
      ];

      const view = render(
        <DocumentList {...defaultProps} documents={idleDocuments} totalCount={1} onDelete={onDelete} />,
      );

      await user.click(screen.getByRole('button', { name: 'More actions for Busy Transition Paper' }));
      await user.click(screen.getByRole('menuitem', { name: 'Delete' }));
      const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
      const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });
      const cancelButton = within(confirmDialog).getByRole('button', { name: 'Cancel' });
      expect(confirmButton).toBeEnabled();

      view.rerender(
        <DocumentList
          {...defaultProps}
          documents={[
            createTestDocument({
              id: '1',
              filename: 'doc1.pdf',
              title: 'Busy Transition Paper',
              processingStatus: 'processing',
            }),
          ]}
          totalCount={1}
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

    it('uses the same confirmation dialog from DocumentDetailsDialog', async () => {
      const user = userEvent.setup();
      let resolveDelete!: () => void;
      const onDelete = vi.fn(
        () =>
          new Promise<void>((resolve) => {
            resolveDelete = resolve;
          }),
      );
      const fetchSpy = vi.spyOn(global, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/weaviate/documents/1') {
          return new Response(
            JSON.stringify({
              document_id: '1',
              job_id: null,
              user_id: 1,
              filename: 'doc1.pdf',
              title: 'Detailed Paper Title',
              status: 'COMPLETED',
              upload_timestamp: '2024-01-01T00:00:00Z',
              processing_started_at: null,
              processing_completed_at: null,
              file_size_bytes: 1024,
              weaviate_tenant: 'tenant-1',
              chunk_count: 10,
              error_message: null,
              source_provenance: null,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(JSON.stringify({ files: [], jobs: [], total: 0, limit: 50, offset: 0 }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      });

      try {
        render(
          <DocumentList
            {...defaultProps}
            documents={[createTestDocument({ id: '1', filename: 'doc1.pdf', title: 'Detailed Paper Title' })]}
            totalCount={1}
            onDelete={onDelete}
          />,
        );

        await user.click(screen.getByRole('button', { name: 'More actions for Detailed Paper Title' }));
        await user.click(screen.getByRole('menuitem', { name: 'View Details' }));

        const detailsDialog = await screen.findByRole('dialog');
        const detailsDeleteButton = await within(detailsDialog).findByRole('button', { name: 'Delete' });
        await waitFor(() => expect(detailsDeleteButton).toBeEnabled());
        await user.click(detailsDeleteButton);

        expect(onDelete).not.toHaveBeenCalled();

        const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
        expect(confirmDialog).toHaveAccessibleDescription(
          '"Detailed Paper Title" and any added supplements or review sessions for it will be permanently deleted from your Library. This cannot be undone.',
        );

        await user.click(within(confirmDialog).getByRole('button', { name: 'Delete paper' }));

        expect(onDelete).toHaveBeenCalledTimes(1);
        expect(onDelete).toHaveBeenCalledWith('1');
        expect(await within(confirmDialog).findByRole('button', { name: 'Deleting…' })).toBeDisabled();

        resolveDelete();
        await waitFor(() => {
          expect(screen.queryByRole('dialog', { name: 'Delete this paper?' })).not.toBeInTheDocument();
        });
      } finally {
        fetchSpy.mockRestore();
      }
    });

    it.each([
      [
        'marks the paper busy',
        [createTestDocument({ id: '1', filename: 'doc1.pdf', title: 'Detailed Paper Title', processingStatus: 'processing' })],
      ],
      [
        'removes the paper from the list',
        [],
      ],
    ])(
      'disables DocumentDetailsDialog confirmation while keeping Cancel available when a Library refresh %s',
      async (_label, refreshedDocuments) => {
        const user = userEvent.setup();
        const onDelete = vi.fn();
        const fetchSpy = vi.spyOn(global, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
          const url = String(input);
          if (url === '/api/weaviate/documents/1') {
            return new Response(
              JSON.stringify({
                document_id: '1',
                job_id: null,
                user_id: 1,
                filename: 'doc1.pdf',
                title: 'Detailed Paper Title',
                status: 'COMPLETED',
                upload_timestamp: '2024-01-01T00:00:00Z',
                processing_started_at: null,
                processing_completed_at: null,
                file_size_bytes: 1024,
                weaviate_tenant: 'tenant-1',
                chunk_count: 10,
                error_message: null,
                source_provenance: null,
              }),
              { status: 200, headers: { 'Content-Type': 'application/json' } },
            );
          }
          return new Response(
            JSON.stringify({ document_id: '1', files: [], jobs: [], total: 0, limit: 50, offset: 0 }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        });

        try {
          const initialDocuments = [
            createTestDocument({ id: '1', filename: 'doc1.pdf', title: 'Detailed Paper Title' }),
          ];
          const view = render(
            <DocumentList
              {...defaultProps}
              documents={initialDocuments}
              totalCount={1}
              onDelete={onDelete}
            />,
          );

          await user.click(screen.getByRole('button', { name: 'More actions for Detailed Paper Title' }));
          await user.click(screen.getByRole('menuitem', { name: 'View Details' }));

          const detailsDialog = await screen.findByRole('dialog');
          const detailsDeleteButton = await within(detailsDialog).findByRole('button', { name: 'Delete' });
          await waitFor(() => expect(detailsDeleteButton).toBeEnabled());
          await user.click(detailsDeleteButton);

          const confirmDialog = screen.getByRole('dialog', { name: 'Delete this paper?' });
          const confirmButton = within(confirmDialog).getByRole('button', { name: 'Delete paper' });
          const cancelButton = within(confirmDialog).getByRole('button', { name: 'Cancel' });
          expect(confirmButton).toBeEnabled();

          view.rerender(
            <DocumentList
              {...defaultProps}
              documents={refreshedDocuments}
              totalCount={refreshedDocuments.length}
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
        } finally {
          fetchSpy.mockRestore();
        }
      },
    );
  });

  it('navigates to Home with document route state on direct Open in Chat click', () => {
    const loadStartListener = vi.fn();
    window.addEventListener(DOCUMENT_LOAD_START_EVENT, loadStartListener);

    render(<DocumentList {...defaultProps} />);

    const openButtons = screen.getAllByRole('button', { name: 'Open in Chat' });
    expect(openButtons[0]).toBeEnabled();
    expect(openButtons[1]).toBeDisabled();
    fireEvent.click(openButtons[0]);

    expect(sessionStorage.getItem(DOCUMENT_LOADING_STORAGE_KEY)).toBe('true');
    expect(loadStartListener).toHaveBeenCalledTimes(1);
    expect(mockNavigate).toHaveBeenCalledWith('/', {
      state: {
        loadForChatDocument: {
          id: '1',
          filename: 'doc1.pdf',
        },
      },
    });

    window.removeEventListener(DOCUMENT_LOAD_START_EVENT, loadStartListener);
  });

  it('opens Review & Curate from the row overflow menu', async () => {
    const user = userEvent.setup();
    openCurationWorkspaceMock.mockResolvedValue('session-1');

    render(
      <DocumentList
        {...defaultProps}
        documents={[createTestDocument({ id: 'doc-review', filename: 'review.pdf', embeddingStatus: 'completed' })]}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'More actions for review.pdf' }));
    await user.click(screen.getByRole('menuitem', { name: /Review & Curate/i }));

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          documentId: 'doc-review',
        }),
      );
    });
  });

  it('disables Re-embed and Delete menu items for processing documents', async () => {
    const user = userEvent.setup();
    render(<DocumentList {...defaultProps} />);

    await user.click(screen.getByRole('button', { name: 'More actions for doc2.pdf' }));
    expect(screen.getByRole('menuitem', { name: 'Re-embed' })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByRole('menuitem', { name: 'Delete' })).toHaveAttribute('aria-disabled', 'true');
  });

  it('forwards controlled pagination, sorting, loading, and total row count to the grid', () => {
    const onPaginationModelChange = vi.fn();
    const onSortModelChange = vi.fn();
    const { container } = render(
      <DocumentList
        {...defaultProps}
        loading
        totalCount={200}
        paginationModel={{ page: 2, pageSize: 50 }}
        onPaginationModelChange={onPaginationModelChange}
        sortModel={[{ field: 'filename', sort: 'asc' }]}
        onSortModelChange={onSortModelChange}
      />,
    );

    const grid = container.querySelector('[data-testid="documents-table-root"]');
    expect(grid).toBeInTheDocument();
    expect(grid).toHaveAttribute('data-pagination-mode', 'server');
    expect(grid).toHaveAttribute('data-filter-mode', 'server');
    expect(grid).toHaveAttribute('data-sorting-mode', 'server');
    expect(grid).toHaveAttribute('data-row-count', '200');
    expect(grid).toHaveAttribute('data-loading', 'true');
    expect(grid).toHaveAttribute('data-page', '2');
    expect(grid).toHaveAttribute('data-page-size', '50');

    fireEvent.click(screen.getByRole('button', { name: 'Go to next page' }));
    expect(onPaginationModelChange).toHaveBeenCalledWith({ page: 3, pageSize: 50 });

    fireEvent.click(screen.getByText('Paper'));
    expect(onSortModelChange).toHaveBeenCalledWith([{ field: 'filename', sort: 'desc' }]);
  });

  it('sorts rows by Paper and Updated & Actions columns and toggles direction', () => {
    const documents = [
      createTestDocument({
        id: 'doc-gamma',
        filename: 'gamma.pdf',
        creationDate: '2024-01-03T00:00:00.000Z',
      }),
      createTestDocument({
        id: 'doc-alpha',
        filename: 'alpha.pdf',
        creationDate: '2024-01-02T00:00:00.000Z',
      }),
      createTestDocument({
        id: 'doc-beta',
        filename: 'beta.pdf',
        creationDate: '2024-01-01T00:00:00.000Z',
      }),
    ];
    const getRenderedFilenames = () =>
      within(screen.getByRole('table', { name: 'Documents table' }))
        .getAllByRole('row')
        .slice(1)
        .map((row) => within(row).getAllByRole('cell')[0].textContent);

    render(<DocumentList {...defaultProps} documents={documents} />);

    expect(getRenderedFilenames()).toEqual(['gamma.pdf', 'alpha.pdf', 'beta.pdf']);

    const paperHeader = screen.getByText('Paper');
    fireEvent.click(paperHeader);
    expect(getRenderedFilenames()).toEqual(['alpha.pdf', 'beta.pdf', 'gamma.pdf']);
    expect(paperHeader.closest('th')).toHaveAttribute('aria-sort', 'ascending');

    fireEvent.click(paperHeader);
    expect(getRenderedFilenames()).toEqual(['gamma.pdf', 'beta.pdf', 'alpha.pdf']);
    expect(paperHeader.closest('th')).toHaveAttribute('aria-sort', 'descending');

    fireEvent.click(screen.getByText('Updated & Actions'));
    expect(getRenderedFilenames()).toEqual(['beta.pdf', 'alpha.pdf', 'gamma.pdf']);
  });

  it('sorts nullable date values as missing values', () => {
    const documents = [
      createTestDocument({
        id: 'doc-missing',
        filename: 'missing-values.pdf',
        creationDate: null,
      }),
      createTestDocument({
        id: 'doc-zero',
        filename: 'zero-values.pdf',
        creationDate: '1970-01-01T00:00:00.000Z',
      }),
      createTestDocument({
        id: 'doc-current',
        filename: 'current-values.pdf',
        creationDate: '2024-01-01T00:00:00.000Z',
      }),
    ];
    const getRenderedFilenames = () =>
      within(screen.getByRole('table', { name: 'Documents table' }))
        .getAllByRole('row')
        .slice(1)
        .map((row) => within(row).getAllByRole('cell')[0].textContent);

    render(<DocumentList {...defaultProps} documents={documents} />);

    fireEvent.click(screen.getByText('Updated & Actions'));
    expect(getRenderedFilenames()).toEqual([
      'zero-values.pdf',
      'current-values.pdf',
      'missing-values.pdf',
    ]);

    fireEvent.click(screen.getByText('Updated & Actions'));
    expect(getRenderedFilenames()).toEqual([
      'missing-values.pdf',
      'current-values.pdf',
      'zero-values.pdf',
    ]);
  });

  describe('Source & Files column', () => {
    it('renders the Source & Files column header and keeps it non-sortable', () => {
      const onSortModelChange = vi.fn();
      render(
        <DocumentList
          {...defaultProps}
          documents={[createTestDocument({ id: 'doc-1', filename: 'paper.pdf', ready_file_count: 2 })]}
          totalCount={1}
          onSortModelChange={onSortModelChange}
        />,
      );

      const header = screen.getByRole('columnheader', { name: 'Source & Files' });
      expect(header).toHaveTextContent('Source & Files');
      expect(header).not.toHaveAttribute('aria-sort');

      fireEvent.click(within(header).getByText('Source & Files'));
      expect(onSortModelChange).not.toHaveBeenCalled();
    });

    it('renders single, multi, and zero ready file counts with approved screen-reader labels', () => {
      const docs = [
        createTestDocument({ id: 'single', filename: 'single-file.pdf', ready_file_count: 1 }),
        createTestDocument({ id: 'multi', filename: 'multi-file.pdf', ready_file_count: 3 }),
        createTestDocument({ id: 'zero', filename: 'zero-ready.pdf', ready_file_count: 0 }),
      ];

      render(<DocumentList {...defaultProps} documents={docs} totalCount={docs.length} />);

      const singleRow = screen.getByText('single-file.pdf').closest('tr') as HTMLElement;
      expect(within(singleRow).getByText('Uploaded PDF · Main')).toBeInTheDocument();
      expect(within(singleRow).getByText('1 file')).toBeInTheDocument();

      const multiRow = screen.getByText('multi-file.pdf').closest('tr') as HTMLElement;
      expect(within(multiRow).getByText('Uploaded PDF · Main + 2 supp')).toBeInTheDocument();
      expect(within(multiRow).getByText('3 files')).toBeInTheDocument();

      const zeroRow = screen.getByText('zero-ready.pdf').closest('tr') as HTMLElement;
      expect(within(zeroRow).getByText('Uploaded PDF · 0 files')).toBeInTheDocument();
      expect(within(zeroRow).getByText('0 files')).toBeInTheDocument();
    });

    it('does not fabricate file counts when ready_file_count is null, omitted, or invalid', () => {
      const docs = [
        createTestDocument({ id: 'null-count', filename: 'processing-null.pdf', title: 'Processing Null', ready_file_count: null }),
        createTestDocument({ id: 'undefined-count', filename: 'omitted-count.pdf', title: 'Omitted Count' }),
        createTestDocument({ id: 'negative-count', filename: 'negative-count.pdf', title: 'Negative Count', ready_file_count: -1 }),
        createTestDocument({ id: 'fractional-count', filename: 'fractional-count.pdf', title: 'Fractional Count', ready_file_count: 1.5 }),
        createTestDocument({ id: 'nan-count', filename: 'nan-count.pdf', title: 'NaN Count', ready_file_count: Number.NaN }),
      ];

      render(<DocumentList {...defaultProps} documents={docs} totalCount={docs.length} />);

      for (const filename of [
        'processing-null.pdf',
        'omitted-count.pdf',
        'negative-count.pdf',
        'fractional-count.pdf',
        'nan-count.pdf',
      ]) {
        const row = screen.getByText(filename).closest('tr') as HTMLElement;
        const sourceCell = within(row).getAllByRole('cell')[1];
        expect(sourceCell).toHaveTextContent('Uploaded PDF');
        expect(within(sourceCell).queryByText(/\bfiles?\b/i)).not.toBeInTheDocument();
        expect(within(sourceCell).queryByText(/supp/i)).not.toBeInTheDocument();
      }
    });

    it('displays ready_file_count from normalized document list responses', () => {
      const { documents } = normalizeDocumentListResponse({
        documents: [
          {
            document_id: 'normalized-multi',
            user_id: 'user-1',
            filename: 'normalized-multi.pdf',
            title: 'Multi File Paper',
            status: 'COMPLETED',
            upload_timestamp: '2026-11-24T00:00:00Z',
            processing_started_at: null,
            processing_completed_at: null,
            file_size_bytes: 2048,
            weaviate_tenant: 'tenant',
            chunk_count: 12,
            vector_count: 12,
            ready_file_count: 4,
            embedding_status: 'completed',
            error_message: null,
            source_provenance: null,
          },
          {
            document_id: 'normalized-null',
            user_id: 'user-1',
            filename: 'normalized-null.pdf',
            title: 'Still Processing',
            status: 'PROCESSING',
            upload_timestamp: '2026-11-24T00:00:00Z',
            processing_started_at: null,
            processing_completed_at: null,
            file_size_bytes: 2048,
            weaviate_tenant: 'tenant',
            chunk_count: null,
            vector_count: null,
            ready_file_count: null,
            embedding_status: 'pending',
            error_message: null,
            source_provenance: null,
          },
        ],
        total: 2,
        limit: 20,
        offset: 0,
      });

      render(<DocumentList {...defaultProps} documents={documents} totalCount={2} />);

      const multiRow = screen.getByText('normalized-multi.pdf').closest('tr') as HTMLElement;
      expect(within(multiRow).getByText('Uploaded PDF · Main + 3 supp')).toBeInTheDocument();
      expect(within(multiRow).getByText('4 files')).toBeInTheDocument();

      const nullRow = screen.getByText('normalized-null.pdf').closest('tr') as HTMLElement;
      expect(within(nullRow).getByText('Uploaded PDF')).toBeInTheDocument();
    });

    it('supports hiding and restoring the Source & Files column from Table layout', () => {
      render(
        <DocumentList
          {...defaultProps}
          documents={[createTestDocument({ id: 'doc-1', filename: 'paper.pdf', ready_file_count: 2 })]}
          totalCount={1}
        />,
      );

      expect(screen.getByRole('columnheader', { name: 'Source & Files' })).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));
      fireEvent.click(screen.getByRole('checkbox', { name: 'Show Source & Files column' }));
      fireEvent.keyDown(screen.getByRole('presentation'), { key: 'Escape' });
      expect(screen.queryByRole('columnheader', { name: 'Source & Files' })).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Table layout' }));
      fireEvent.click(screen.getByRole('checkbox', { name: 'Show Source & Files column' }));
      fireEvent.keyDown(screen.getByRole('presentation'), { key: 'Escape' });
      expect(screen.getByRole('columnheader', { name: 'Source & Files' })).toBeInTheDocument();
    });
  });

  it('formats dates cleanly in the Updated & Actions column', () => {
    const doc = createTestDocument({
      id: 'date-doc',
      creationDate: '2024-01-01T10:00:00',
    });

    render(<DocumentList {...defaultProps} documents={[doc]} />);

    expect(screen.getByText('Jan 1, 2024')).toBeInTheDocument();
  });

  it('handles empty document list', () => {
    render(<DocumentList {...defaultProps} documents={[]} totalCount={0} />);

    expect(screen.getByText('No documents yet. Upload a PDF to get started.')).toBeInTheDocument();
    const grid = document.querySelector('[data-testid="documents-table-root"]');
    expect(grid).not.toBeInTheDocument();
  });

  it('hides upload controls when rendered as the Library table', () => {
    const { container } = render(
      <DocumentList {...defaultProps} documents={[]} totalCount={0} showUploadControls={false} />,
    );

    expect(screen.getByText('No library documents yet.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /upload document/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/PDF extraction service/i)).not.toBeInTheDocument();
    expect(container.querySelector('input[type="file"]')).not.toBeInTheDocument();
    expect(usePdfExtractionHealthMock).toHaveBeenCalledWith({ enabled: false });
  });

  it('allows selecting multiple files for upload', () => {
    const { container } = render(<DocumentList {...defaultProps} />);
    const fileInput = container.querySelector('input[type="file"]');

    expect(fileInput).toHaveAttribute('multiple');
  });

  it('blocks selecting more than 10 files for upload', () => {
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => {});
    const { container } = render(<DocumentList {...defaultProps} />);
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const files = Array.from(
      { length: 11 },
      (_, index) => new File(['test'], `doc-${index + 1}.pdf`, { type: 'application/pdf' }),
    );

    fireEvent.change(fileInput, { target: { files } });

    expect(alertSpy).toHaveBeenCalledWith('Please select up to 10 PDF files at a time');
    alertSpy.mockRestore();
  });

  it('uploads two selected PDF files', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);

      if (url.includes('/api/weaviate/documents/upload')) {
        return new Response(JSON.stringify({ document_id: crypto.randomUUID() }), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }

      if (url.includes('/api/weaviate/documents/pdf-extraction-health')) {
        return new Response(JSON.stringify({ status: 'healthy', service_url: 'http://pdfx' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }

      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    const onRefresh = vi.fn();
    const { container } = render(<DocumentList {...defaultProps} onRefresh={onRefresh} />);
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const files = [
      new File(['a'], 'doc-a.pdf', { type: 'application/pdf' }),
      new File(['b'], 'doc-b.pdf', { type: 'application/pdf' }),
    ];

    fireEvent.change(fileInput, { target: { files } });

    await waitFor(() => {
      const uploadCalls = fetchSpy.mock.calls.filter(([url]) =>
        String(url).includes('/api/weaviate/documents/upload'),
      );
      expect(uploadCalls).toHaveLength(2);
    });

    await waitFor(() => {
      expect(onRefresh).toHaveBeenCalled();
    });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    fetchSpy.mockRestore();
  });

  it('shows one background-processing toast after a successful single upload', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);

      if (url.includes('/api/weaviate/documents/upload')) {
        return new Response(JSON.stringify({ document_id: crypto.randomUUID() }), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }

      if (url.includes('/api/weaviate/documents/pdf-extraction-health')) {
        return new Response(JSON.stringify({ status: 'healthy', service_url: 'http://pdfx' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }

      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    const { container } = render(<DocumentList {...defaultProps} />);
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const files = [new File(['a'], 'doc-a.pdf', { type: 'application/pdf' })];

    fireEvent.change(fileInput, { target: { files } });

    await waitFor(() => {
      expect(emitGlobalToastMock).toHaveBeenCalledTimes(1);
    });

    expect(emitGlobalToastMock).toHaveBeenCalledWith({
      message: 'Your PDFs are processing in the background. You can safely navigate away.',
      severity: 'info',
      autoHideDurationMs: 6000,
      anchorOrigin: { vertical: 'bottom', horizontal: 'left' },
    });

    fetchSpy.mockRestore();
  });

  it('shows one background-processing toast for a multi-file upload initiation event', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);

      if (url.includes('/api/weaviate/documents/upload')) {
        return new Response(JSON.stringify({ document_id: crypto.randomUUID() }), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }

      if (url.includes('/api/weaviate/documents/pdf-extraction-health')) {
        return new Response(JSON.stringify({ status: 'healthy', service_url: 'http://pdfx' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }

      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    const { container } = render(<DocumentList {...defaultProps} />);
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const files = [
      new File(['a'], 'doc-a.pdf', { type: 'application/pdf' }),
      new File(['b'], 'doc-b.pdf', { type: 'application/pdf' }),
    ];

    fireEvent.change(fileInput, { target: { files } });

    await waitFor(() => {
      const uploadCalls = fetchSpy.mock.calls.filter(([url]) =>
        String(url).includes('/api/weaviate/documents/upload'),
      );
      expect(uploadCalls).toHaveLength(2);
    });

    expect(emitGlobalToastMock).toHaveBeenCalledTimes(1);

    fetchSpy.mockRestore();
  });

  it('applies hover effects on rows', () => {
    const { container } = render(<DocumentList {...defaultProps} />);

    const rows = container.querySelectorAll('[data-testid="document-table-row"]');
    expect(rows.length).toBeGreaterThan(0);

    rows.forEach((row) => {
      expect(row).toHaveStyle({ cursor: 'pointer' });
    });
  });

  describe('checkbox selection for batch processing', () => {
    it('renders checkboxes when checkboxSelection is enabled', () => {
      const onSelectionChange = vi.fn();
      render(
        <DocumentList
          {...defaultProps}
          checkboxSelection={true}
          onSelectionChange={onSelectionChange}
        />,
      );

      const checkboxes = document.querySelectorAll('input[type="checkbox"]');
      expect(checkboxes.length).toBeGreaterThan(0);
    });

    it('does not render checkboxes when checkboxSelection is false', () => {
      render(
        <DocumentList
          {...defaultProps}
          checkboxSelection={false}
        />,
      );

      const checkboxColumn = screen.queryByRole('checkbox', { name: 'Select all documents on this page' });
      expect(checkboxColumn).not.toBeInTheDocument();
    });

    it('keeps callback-only selection uncontrolled and accumulates selected rows', async () => {
      const onSelectionChange = vi.fn();
      render(
        <DocumentList
          {...defaultProps}
          checkboxSelection={true}
          onSelectionChange={onSelectionChange}
        />,
      );

      const checkboxes = document.querySelectorAll('input[type="checkbox"]');
      const firstRowCheckbox = checkboxes[1];
      fireEvent.click(firstRowCheckbox);

      expect(firstRowCheckbox).toBeChecked();
      expect(onSelectionChange).toHaveBeenLastCalledWith(['1']);

      const secondRowCheckbox = document.querySelectorAll('input[type="checkbox"]')[2];
      fireEvent.click(secondRowCheckbox);

      expect(secondRowCheckbox).toBeChecked();
      expect(onSelectionChange).toHaveBeenLastCalledWith(['1', '2']);
    });

    it('supports controlled selection via selectedIds prop', () => {
      const onSelectionChange = vi.fn();
      render(
        <DocumentList
          {...defaultProps}
          checkboxSelection={true}
          selectedIds={['1', '2']}
          onSelectionChange={onSelectionChange}
        />,
      );

      const checkboxes = document.querySelectorAll('input[type="checkbox"]:checked');
      expect(checkboxes.length).toBeGreaterThanOrEqual(2);
    });

    it('defaults checkboxSelection to false', () => {
      render(<DocumentList {...defaultProps} />);

      const checkboxColumn = screen.queryByRole('checkbox', { name: 'Select all documents on this page' });
      expect(checkboxColumn).not.toBeInTheDocument();
    });
  });

  describe('edit document functionality', () => {
    it('shows Edit Metadata menu item when onMetadataUpdate is provided', async () => {
      const user = userEvent.setup();
      const onMetadataUpdate = vi.fn();
      render(
        <DocumentList
          {...defaultProps}
          onMetadataUpdate={onMetadataUpdate}
        />,
      );

      await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
      expect(screen.getByRole('menuitem', { name: 'Edit Metadata' })).toBeInTheDocument();
    });

    it('omits Edit Metadata menu item when onMetadataUpdate is not provided', async () => {
      const user = userEvent.setup();
      render(<DocumentList {...defaultProps} />);

      await user.click(screen.getByRole('button', { name: 'More actions for doc1.pdf' }));
      expect(screen.queryByRole('menuitem', { name: 'Edit Metadata' })).not.toBeInTheDocument();
    });
  });

  describe('download dialog supplemental-files handoff', () => {
    it('closes Download dialog and opens DocumentDetailsDialog on the Files section when clicking Open Files in Details', async () => {
      const user = userEvent.setup();
      const docId = 'doc-with-supplements';
      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === `/api/weaviate/documents/${docId}/download-info`) {
          return new Response(JSON.stringify({
            pdf_available: true,
            pdf_size: 2048,
            pdfx_json_available: false,
            pdfx_json_size: null,
            processed_json_available: true,
            processed_json_size: 256,
            source_markdown_available: false,
            source_markdown_size: null,
            viewer_mode: 'local_pdf',
            filename: 'paper-with-supplements.pdf',
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (url === `/api/pdf-viewer/documents/${docId}/files`) {
          return new Response(JSON.stringify({
            document_id: docId,
            files: [
              {
                file_id: 'file-main',
                role: 'main',
                display_name: 'paper-with-supplements.pdf',
                display_mode: 'local_pdf',
                status: 'ready',
                tab_order: 0,
                page_count: 8,
                content_url: `/api/pdf-viewer/documents/${docId}/files/file-main/content`,
                download_url: `/api/weaviate/documents/${docId}/files/file-main/download`,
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
                download_url: `/api/weaviate/documents/${docId}/files/file-supp-1/download`,
                text_url: `/api/pdf-viewer/documents/${docId}/files/file-supp-1/text`,
              },
            ],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (url === `/api/weaviate/documents/${docId}`) {
          return new Response(JSON.stringify({
            document_id: docId,
            job_id: null,
            user_id: 1,
            filename: 'paper-with-supplements.pdf',
            title: 'Paper With Supplements',
            status: 'completed',
            upload_timestamp: '2026-01-01T00:00:00.000Z',
            processing_started_at: null,
            processing_completed_at: null,
            file_size_bytes: 2048,
            weaviate_tenant: 'tenant',
            chunk_count: 10,
            ready_file_count: 2,
            error_message: null,
            source_provenance: null,
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (url.startsWith('/api/weaviate/pdf-jobs?')) {
          return new Response(JSON.stringify({ jobs: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url === '/api/weaviate/documents/source-provider') {
          return new Response(JSON.stringify({ provider: null, import_enabled: false, presentation: null }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      try {
        render(
          <DocumentList
            {...defaultProps}
            documents={[
              createTestDocument({
                id: docId,
                filename: 'paper-with-supplements.pdf',
                title: 'Paper With Supplements',
                ready_file_count: 2,
              }),
            ]}
            totalCount={1}
          />,
        );

        await user.click(screen.getByRole('button', { name: 'More actions for Paper With Supplements' }));
        await user.click(screen.getByRole('menuitem', { name: 'Download' }));

        expect(await screen.findByText('Download Document Files')).toBeInTheDocument();
        expect(await screen.findByText('This paper also has 1 supplemental file.')).toBeInTheDocument();

        await user.click(screen.getByRole('button', { name: 'Open Files in Details' }));

        await waitFor(() => {
          expect(screen.queryByText('Download Document Files')).not.toBeInTheDocument();
        });
        const filesList = await screen.findByRole('list', { name: 'Files in this paper' });
        expect(within(filesList).getByRole('button', { name: 'Download PDF for paper-with-supplements.pdf' })).toBeInTheDocument();
        expect(within(filesList).getByRole('button', { name: 'Download .md for Table_S1.xlsx' })).toBeInTheDocument();
      } finally {
        vi.unstubAllGlobals();
      }
    });
  });
});
