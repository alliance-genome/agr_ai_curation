import React, { Suspense, lazy, useState, useEffect, useMemo, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Alert, Box, Button, Snackbar, Typography, alpha } from '@mui/material';
import { PlaylistPlay as BatchIcon } from '@mui/icons-material';
import { useNavigate } from 'react-router-dom';
import { tactileButtonSx } from '@/components/common/buttonStyles';
import type {
  DocumentPaginationModel,
  DocumentSortModel,
} from '@/features/documents/documentTableTypes';
import {
  paperSourceFilesQueryKey,
  paperUploadOptionsQueryKey,
} from '@/components/weaviate/DocumentFilesSection';
import {
  fetchDocumentList,
  markDocumentsListRefreshHandled,
  subscribeDocumentReferenceChanged,
  subscribeDocumentsListInvalidated,
  useDeleteDocument,
  useReembedDocument,
} from '../../services/weaviate';
import type {
  DocumentSummary,
  DocumentFilter,
} from '../../services/weaviate';

const DocumentList = lazy(() => import('../../components/weaviate/DocumentList'));
const InlineFilterBar = lazy(() => import('../../components/weaviate/InlineFilterBar'));

const MAX_BATCH_DOCUMENT_SELECTION = 10;
const DOCUMENTS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const;

const configuredDocumentsPageSize = Number(import.meta.env.VITE_DOCUMENTS_LIBRARY_DEFAULT_PAGE_SIZE ?? 20);
const DEFAULT_DOCUMENTS_PAGE_SIZE = DOCUMENTS_PAGE_SIZE_OPTIONS.includes(
  configuredDocumentsPageSize as (typeof DOCUMENTS_PAGE_SIZE_OPTIONS)[number],
)
  ? configuredDocumentsPageSize
  : 20;
const configuredDocumentsSearchDebounceMs = Number(
  import.meta.env.VITE_DOCUMENTS_LIBRARY_SEARCH_DEBOUNCE_MS ?? 300,
);
const DOCUMENTS_SEARCH_DEBOUNCE_MS = Number.isFinite(configuredDocumentsSearchDebounceMs)
  ? Math.max(0, configuredDocumentsSearchDebounceMs)
  : 300;

const sortFieldForApi = (field: string | undefined): string => {
  switch (field) {
    case 'filename':
      return field;
    case 'creationDate':
    default:
      return 'creationDate';
  }
};

export const lastDocumentPage = (totalDocuments: number, pageSize: number): number => (
  Math.max(0, Math.ceil(totalDocuments / pageSize) - 1)
);

const useDebouncedDocumentSearchTerm = (searchTerm: string): string => {
  const [debouncedSearchTerm, setDebouncedSearchTerm] = useState(searchTerm);

  useEffect(() => {
    const timeoutId = window.setTimeout(
      () => setDebouncedSearchTerm(searchTerm),
      DOCUMENTS_SEARCH_DEBOUNCE_MS,
    );
    return () => window.clearTimeout(timeoutId);
  }, [searchTerm]);

  return debouncedSearchTerm;
};

function DocumentsPageSectionFallback() {
  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', alignItems: 'center', minHeight: 160 }}>
      <Typography variant="body2" sx={{
        color: "text.secondary"
      }}>
        Loading documents UI...
      </Typography>
    </Box>
  );
}

const DocumentsPage: React.FC = () => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [documents, setDocuments] = useState<DocumentSummary[]>([]);
  const [loading, setLoading] = useState(false);
  const [totalCount, setTotalCount] = useState(0);
  const [filters, setFilters] = useState<DocumentFilter>({});
  const [paginationModel, setPaginationModel] = useState<DocumentPaginationModel>({
    page: 0,
    pageSize: DEFAULT_DOCUMENTS_PAGE_SIZE,
  });
  const [sortModel, setSortModel] = useState<DocumentSortModel>([
    { field: 'creationDate', sort: 'desc' },
  ]);
  const [selectedDocumentIds, setSelectedDocumentIds] = useState<string[]>([]);
  const [snackbar, setSnackbar] = useState<{
    open: boolean;
    message: string;
    severity: 'success' | 'error' | 'info';
  }>({ open: false, message: '', severity: 'info' });
  const requestControllerRef = useRef<AbortController | null>(null);
  const documentRequestIdRef = useRef(0);
  const mountedRef = useRef(true);
  const deletingDocumentIdsRef = useRef<Set<string>>(new Set());
  const debouncedSearchTerm = useDebouncedDocumentSearchTerm(filters.searchTerm ?? '');
  const { mutateAsync: deleteDocument } = useDeleteDocument();
  const { mutateAsync: reembedDocument } = useReembedDocument();

  const queryFilters = useMemo(
    () => ({
      searchTerm: debouncedSearchTerm || undefined,
      embeddingStatus: filters.embeddingStatus,
      dateFrom: filters.dateFrom,
      dateTo: filters.dateTo,
    }),
    [
      debouncedSearchTerm,
      filters.dateFrom,
      filters.dateTo,
      filters.embeddingStatus,
    ],
  );

  const latestListQueryRef = useRef({ paginationModel, queryFilters, sortModel });
  latestListQueryRef.current = { paginationModel, queryFilters, sortModel };

  const handleRefresh = React.useCallback(async () => {
    if (!mountedRef.current) {
      return;
    }
    markDocumentsListRefreshHandled();
    const {
      paginationModel: currentPagination,
      queryFilters: currentFilters,
      sortModel: currentSort,
    } = latestListQueryRef.current;
    requestControllerRef.current?.abort();
    const requestController = new AbortController();
    requestControllerRef.current = requestController;
    const requestId = documentRequestIdRef.current + 1;
    documentRequestIdRef.current = requestId;
    setLoading(true);
    try {
      console.log('[DocumentsPage] Refresh start');
      const data = await fetchDocumentList({
        page: currentPagination.page,
        pageSize: currentPagination.pageSize,
        sortBy: sortFieldForApi(currentSort[0]?.field),
        sortOrder: currentSort[0]?.sort === 'asc' ? 'asc' : 'desc',
        search: currentFilters.searchTerm,
        embeddingStatus: currentFilters.embeddingStatus,
        dateFrom: currentFilters.dateFrom,
        dateTo: currentFilters.dateTo,
      }, {
        signal: requestController.signal,
      });
      if (!mountedRef.current || requestId !== documentRequestIdRef.current) {
        return;
      }
      const totalItems = data.total;
      const lastPage = lastDocumentPage(totalItems, currentPagination.pageSize);
      if (currentPagination.page > lastPage) {
        setPaginationModel((previous) => ({ ...previous, page: lastPage }));
        return;
      }
      setDocuments(data.documents);
      setTotalCount(totalItems);
      console.log('[DocumentsPage] Refresh success', { count: data.documents.length });
    } catch (error) {
      if (
        !mountedRef.current
        || requestController.signal.aborted
        || requestId !== documentRequestIdRef.current
      ) {
        return;
      }
      console.error('Error fetching documents:', error);
      setSnackbar({
        open: true,
        message: error instanceof Error ? error.message : 'Failed to load documents',
        severity: 'error',
      });
    } finally {
      if (mountedRef.current && requestId === documentRequestIdRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    const unsubscribe = subscribeDocumentsListInvalidated(() => {
      void handleRefresh();
    });
    const unsubscribeCrossTabReference = subscribeDocumentReferenceChanged((changedDocumentId) => {
      void queryClient.invalidateQueries({ queryKey: ['documents'] });
      void queryClient.invalidateQueries({
        queryKey: ['document', changedDocumentId],
        refetchType: 'inactive',
      });
      void queryClient.invalidateQueries({
        queryKey: paperUploadOptionsQueryKey(changedDocumentId),
      });
      void queryClient
        .cancelQueries({ queryKey: paperSourceFilesQueryKey(changedDocumentId) })
        .then(() => {
          queryClient.removeQueries({ queryKey: paperSourceFilesQueryKey(changedDocumentId) });
        });
      void handleRefresh();
    });
    return () => {
      mountedRef.current = false;
      unsubscribe();
      unsubscribeCrossTabReference();
      requestControllerRef.current?.abort();
    };
  }, [handleRefresh, queryClient]);

  useEffect(() => {
    console.log('[DocumentsPage] Mounted – triggering initial refresh');
    void handleRefresh();
  }, [handleRefresh, paginationModel, queryFilters, sortModel]);

  const handleDelete = React.useCallback(async (id: string) => {
    if (deletingDocumentIdsRef.current.has(id)) {
      return;
    }
    deletingDocumentIdsRef.current.add(id);
    try {
      await deleteDocument(id);
      void handleRefresh();
    } catch (error) {
      console.error('Error deleting document:', error);
      throw error;
    } finally {
      deletingDocumentIdsRef.current.delete(id);
    }
  }, [deleteDocument, handleRefresh]);

  const handleReembed = React.useCallback(async (id: string) => {
    try {
      await reembedDocument(id);
      void handleRefresh();
    } catch (error) {
      console.error('Error re-embedding document:', error);
      setSnackbar({
        open: true,
        message: error instanceof Error ? error.message : 'Failed to re-embed document',
        severity: 'error',
      });
    }
  }, [handleRefresh, reembedDocument]);

  const handleMetadataUpdate = React.useCallback(async (
    documentId: string,
    title: string,
    filename: string,
  ) => {
    const response = await fetch(`/api/weaviate/documents/${documentId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
      body: JSON.stringify({ title, filename }),
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || 'Failed to update document metadata');
    }
    const payload = (await response.json()) as { title?: string | null; filename: string };
    const savedTitle = payload.title ?? null;
    setDocuments((previousDocuments) => previousDocuments.map((document) => (
      document.id === documentId
        ? { ...document, title: savedTitle, filename: payload.filename }
        : document
    )));
    setSnackbar({
      open: true,
      message: 'Document title and PDF filename updated.',
      severity: 'success',
    });
  }, []);

  const handleFilterChange = React.useCallback((newFilters: DocumentFilter) => {
    setFilters(newFilters);
    setPaginationModel((previous) => ({ ...previous, page: 0 }));
    setSelectedDocumentIds([]);
  }, []);

  const handleClearFilters = React.useCallback(() => {
    setFilters({});
    setPaginationModel((previous) => ({ ...previous, page: 0 }));
    setSelectedDocumentIds([]);
  }, []);

  const handlePaginationModelChange = React.useCallback((nextPaginationModel: DocumentPaginationModel) => {
    setPaginationModel(nextPaginationModel);
    setSelectedDocumentIds([]);
  }, []);

  const handleSortModelChange = React.useCallback((nextSortModel: DocumentSortModel) => {
    setSortModel(nextSortModel);
    setPaginationModel((previous) => ({ ...previous, page: 0 }));
    setSelectedDocumentIds([]);
  }, []);

  // Navigate to batch page with selected documents
  const handleStartBatch = React.useCallback(() => {
    // Get full document info for selected IDs
    const selectedDocs = documents.filter(doc => selectedDocumentIds.includes(doc.id));
    navigate('/batch', {
      state: {
        selectedDocumentIds,
        selectedDocuments: selectedDocs.map(doc => ({
          id: doc.id,
          title: doc.title || doc.filename,
        })),
      },
    });
  }, [documents, navigate, selectedDocumentIds]);

  const handleSelectionChange = React.useCallback((ids: string[]) => {
    if (ids.length <= MAX_BATCH_DOCUMENT_SELECTION) {
      setSelectedDocumentIds(ids);
      return;
    }

    setSelectedDocumentIds(ids.slice(0, MAX_BATCH_DOCUMENT_SELECTION));
    setSnackbar({
      open: true,
      message: `You can select up to ${MAX_BATCH_DOCUMENT_SELECTION} documents per batch.`,
      severity: 'info',
    });
  }, []);

  const filterBar = React.useMemo(
    () => (
      <Box sx={{ flex: '1 1 auto', minWidth: 0 }}>
        <Suspense fallback={<DocumentsPageSectionFallback />}>
          <InlineFilterBar
            filters={filters}
            onFilterChange={handleFilterChange}
            onClear={handleClearFilters}
          />
        </Suspense>
      </Box>
    ),
    [filters, handleClearFilters, handleFilterChange]
  );

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        flex: '1 1 auto',
        minHeight: 0,
        height: '100%',
        width: '100%',
        overflow: 'hidden',
      }}
    >
      {/* Selection Bar - shows when documents are selected */}
      {selectedDocumentIds.length > 0 && (
        <Box
          role="region"
          aria-label="Selected documents actions"
          data-testid="documents-bulk-selection-bar"
          sx={(theme) => ({
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 1.5,
            px: 2,
            py: 0.875,
            mb: 1,
            borderRadius: '6px',
            bgcolor: alpha(theme.palette.primary.main, 0.12),
            border: `1px solid ${alpha(theme.palette.primary.main, 0.35)}`,
          })}
        >
          <Typography
            variant="body2"
            sx={(theme) => ({
              fontWeight: 600,
              fontSize: '0.8125rem',
              color: theme.palette.mode === 'dark'
                ? theme.palette.primary.light
                : theme.palette.primary.dark,
            })}
          >
            {selectedDocumentIds.length} selected (max {MAX_BATCH_DOCUMENT_SELECTION})
          </Typography>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <Button
              size="small"
              variant="outlined"
              onClick={() => setSelectedDocumentIds([])}
              sx={tactileButtonSx}
            >
              Clear
            </Button>
            <Button
              size="small"
              variant="contained"
              startIcon={<BatchIcon sx={{ fontSize: 18 }} />}
              onClick={handleStartBatch}
            >
              Start Batch
            </Button>
          </Box>
        </Box>
      )}

      {/* Main Content */}
      <Box
        sx={{
          flex: '1 1 auto',
          minHeight: 0,
          display: 'flex',
          flexDirection: 'column',
          overflow: 'hidden',
        }}
      >
        <Suspense fallback={<DocumentsPageSectionFallback />}>
          <DocumentList
            documents={documents}
            loading={loading}
            totalCount={totalCount}
            onDelete={handleDelete}
            onReembed={handleReembed}
            onRefresh={handleRefresh}
            onMetadataUpdate={handleMetadataUpdate}
            showUploadControls={false}
            checkboxSelection={true}
            selectedIds={selectedDocumentIds}
            onSelectionChange={handleSelectionChange}
            filterBar={filterBar}
            paginationModel={paginationModel}
            onPaginationModelChange={handlePaginationModelChange}
            sortModel={sortModel}
            onSortModelChange={handleSortModelChange}
          />
        </Suspense>
      </Box>

      <Snackbar
        open={snackbar.open}
        autoHideDuration={4000}
        onClose={() => setSnackbar((prev) => ({ ...prev, open: false }))}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
      >
        <Alert
          severity={snackbar.severity}
          onClose={() => setSnackbar((prev) => ({ ...prev, open: false }))}
          sx={{ width: '100%' }}
        >
          {snackbar.message}
        </Alert>
      </Snackbar>
    </Box>
  );
};

export default DocumentsPage;
