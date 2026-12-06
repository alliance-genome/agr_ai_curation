import React, { useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import {
  columnOrderingFeature,
  columnResizingFeature,
  columnSizingFeature,
  columnVisibilityFeature,
  createColumnHelper,
  createSortedRowModel,
  rowPaginationFeature,
  rowSelectionFeature,
  rowSortingFeature,
  tableFeatures,
  type ColumnSizingState,
  type ColumnVisibilityState,
  type PaginationState,
  type RowSelectionState,
  type SortingState,
  type Updater,
  useTable,
} from '@tanstack/react-table';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  LinearProgress,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Paper,
  Popover,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  TableSortLabel,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
  alpha,
} from '@mui/material';
import {
  ArrowDownward,
  ArrowUpward,
  CloudUpload,
  Delete,
  Download,
  Edit,
  FileOpen,
  MoreHoriz,
  RateReview,
  Refresh,
  RestartAlt,
  ViewColumn,
  Visibility,
} from '@mui/icons-material';
import DeleteDocumentDialog, { getPaperDisplayName } from './DeleteDocumentDialog';
import DocumentDetailsDialog from './DocumentDetailsDialog';
import DocumentDownloadDialog from './DocumentDownloadDialog';
import { documentSourceProviderConfigQueryKey } from './DocumentFilesSection';
import EditDocumentDialog from './EditDocumentDialog';
import { filesCountAriaLabel } from './paperFileReasonText';
import {
  DocumentSourceProvenance,
  DocumentSourceProviderConfiguration,
  DocumentSummary,
  fetchDocumentSourceProviderConfiguration,
  isActiveDocumentStatus,
  usePdfExtractionHealth,
} from '../../services/weaviate';
import { emitGlobalToast } from '../../lib/globalNotifications';
import {
  documentReferenceLinkLabel,
  documentSourceProviderLabel,
  documentSourceReferenceLabel,
  resolveLinkedProviderBadgeLabel,
  resolveProviderShortLabelFromMetadata,
} from '../../utils/documentSourcePresentation';
import {
  uploadPdfDocument,
  validatePdfSelection,
} from '@/features/documents/pdfUploadFlow';
import { useLoadDocumentForChat } from '@/features/documents/useLoadDocumentForChat';
import { openCurationWorkspace } from '@/features/curation/navigation/openCurationWorkspace';
import { RESULT_QUOTES_REMOVED_FILE_ERROR_CODE } from '@/features/curation/services/api';
import { CurationWorkspaceRequestError } from '@/features/curation/services/curationWorkspaceService';
import { useAuth } from '@/contexts/AuthContext';
import {
  getTactileButtonSx,
  getTactileIconButtonSx,
  tactileButtonSx,
  tactileIconButtonSx,
} from '@/components/common/buttonStyles';
import {
  clearDocumentTablePreferences,
  defaultDocumentTablePreferences,
  hasCustomDocumentTablePreferences,
  loadDocumentTablePreferences,
  normalizeDocumentTablePreferences,
  reorderDocumentTableColumns,
  saveDocumentTablePreferences,
  type DocumentTableDensity,
  type DocumentTablePreferences,
} from '@/features/documents/documentTablePreferences';
import type {
  DocumentPaginationModel,
  DocumentSortModel,
} from '@/features/documents/documentTableTypes';

interface DocumentListProps {
  documents: DocumentSummary[];
  loading: boolean;
  totalCount: number;
  onDelete: (id: string) => Promise<void> | void;
  onReembed: (id: string) => void;
  onRefresh: () => void;
  pipelineBusy?: boolean;
  pipelineMessage?: string;
  onPipelineStateChange?: (busy: boolean, message?: string) => void;
  /** Enable checkbox selection for batch processing */
  checkboxSelection?: boolean;
  /** Controlled selection - array of selected document IDs */
  selectedIds?: string[];
  /** Called when selection changes with array of selected IDs */
  onSelectionChange?: (ids: string[]) => void;
  /** Called when document title or source filename is updated */
  onMetadataUpdate?: (documentId: string, title: string, filename: string) => Promise<void>;
  /** Optional filter bar component to render above the table */
  filterBar?: React.ReactNode;
  /** Show PDF upload and extraction-health controls above the inventory table */
  showUploadControls?: boolean;
  /** Server-backed page state for large document libraries. */
  paginationModel?: DocumentPaginationModel;
  /** Called when the user requests another page or page size. */
  onPaginationModelChange?: (model: DocumentPaginationModel) => void;
  /** Server-backed sort state for document fields supported by the API. */
  sortModel?: DocumentSortModel;
  /** Called when the user changes sort order. */
  onSortModelChange?: (model: DocumentSortModel) => void;
}

const PDF_BACKGROUND_PROCESSING_TOAST =
  'Your PDFs are processing in the background. You can safely navigate away.';
const PDF_BACKGROUND_PROCESSING_TOAST_AUTO_HIDE_MS = 6000;

const DOCUMENT_COLUMN_OPTIONS = [
  { field: 'filename', label: 'Paper' },
  { field: 'sourceAndFiles', label: 'Source & Files' },
  { field: 'processingStatus', label: 'Status' },
  { field: 'creationDate', label: 'Updated & Actions' },
] as const;
const DOCUMENT_COLUMN_FIELDS = DOCUMENT_COLUMN_OPTIONS.map(({ field }) => field);
const DOCUMENT_PAGE_SIZE_OPTIONS = [10, 20, 50, 100];
const DOCUMENT_SELECTION_COLUMN_ID = '_selection';
const COLUMN_RESIZE_KEYBOARD_STEP = 10;
const VISUALLY_HIDDEN_SX = {
  border: 0,
  clip: 'rect(0 0 0 0)',
  height: '1px',
  margin: '-1px',
  overflow: 'hidden',
  padding: 0,
  position: 'absolute',
  whiteSpace: 'nowrap',
  width: '1px',
} as const;

const DOCUMENT_TABLE_FEATURES = tableFeatures({
  columnOrderingFeature,
  columnSizingFeature,
  columnResizingFeature,
  columnVisibilityFeature,
  rowPaginationFeature,
  rowSelectionFeature,
  rowSortingFeature,
  sortedRowModel: createSortedRowModel(),
});

const documentColumnHelper = createColumnHelper<typeof DOCUMENT_TABLE_FEATURES, DocumentSummary>();

const applyUpdater = <T,>(updater: Updater<T>, current: T): T => (
  typeof updater === 'function'
    ? (updater as (previous: T) => T)(current)
    : updater
);

const toTanStackSorting = (sortModel: DocumentSortModel): SortingState => (
  sortModel.map(({ field, sort }) => ({ id: field, desc: sort === 'desc' }))
);

const fromTanStackSorting = (sorting: SortingState): DocumentSortModel => (
  sorting.map(({ id, desc }) => ({ field: id, sort: desc ? 'desc' : 'asc' }))
);

const toRowSelection = (ids: readonly string[]): RowSelectionState => Object.fromEntries(
  ids.map((id) => [id, true] as const),
);

const compareTextValues = (left: unknown, right: unknown): number => {
  const leftValue = left == null ? '' : String(left);
  const rightValue = right == null ? '' : String(right);

  return leftValue.localeCompare(rightValue, undefined, {
    numeric: true,
    sensitivity: 'base',
  });
};

export const documentDisplayStatus = (document: DocumentSummary): string => {
  const processingStatus = String(document.processingStatus || '').toLowerCase();
  const embeddingStatus = String(document.embeddingStatus || '').toLowerCase();

  if (processingStatus === 'failed') {
    return 'failed';
  }
  if (isActiveDocumentStatus(processingStatus)) {
    return processingStatus;
  }
  if (embeddingStatus === 'failed' || embeddingStatus === 'partial') {
    return embeddingStatus;
  }
  if (isActiveDocumentStatus(embeddingStatus)) {
    return embeddingStatus;
  }
  return processingStatus || embeddingStatus || 'pending';
};

const compareNumberValues = (left: unknown, right: unknown): number => {
  const toComparableNumber = (value: unknown): number | null => {
    if (value === null || value === undefined) {
      return null;
    }

    if (typeof value === 'string' && value.trim() === '') {
      return null;
    }

    const numberValue = typeof value === 'number' ? value : Number(value);
    return Number.isFinite(numberValue) ? numberValue : null;
  };
  const leftComparable = toComparableNumber(left);
  const rightComparable = toComparableNumber(right);

  if (leftComparable === null && rightComparable === null) return 0;
  if (leftComparable === null) return 1;
  if (rightComparable === null) return -1;

  return leftComparable - rightComparable;
};

const compareDateValues = (left: unknown, right: unknown): number => {
  const toTimestamp = (value: unknown): number | null => {
    if (value instanceof Date) {
      return value.getTime();
    }

    if (typeof value !== 'string' || value.trim() === '') {
      return null;
    }

    const timestamp = Date.parse(value);
    return Number.isFinite(timestamp) ? timestamp : null;
  };

  return compareNumberValues(toTimestamp(left), toTimestamp(right));
};

const isDocumentBusy = (document: DocumentSummary): boolean => {
  const processingStatus = String(document.processingStatus || '').toLowerCase();
  const embeddingStatus = String(document.embeddingStatus || '').toLowerCase();
  return isActiveDocumentStatus(processingStatus) || embeddingStatus === 'processing';
};

const isValidReadyFileCount = (value: unknown): value is number => (
  typeof value === 'number' && Number.isInteger(value) && value >= 0
);

const formatFileSize = (bytes: number | null | undefined): string => {
  if (bytes === null || bytes === undefined) return '—';
  if (bytes === 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(2))} ${sizes[i]}`;
};

const formatRelativeDate = (value: string | null | undefined): { label: string; full: string } => {
  if (!value) {
    return { label: '—', full: 'Date unavailable' };
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return { label: '—', full: 'Date unavailable' };
  }

  const full = date.toLocaleString('en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });

  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  if (diffMs >= 0) {
    const diffMinutes = Math.floor(diffMs / 60_000);
    if (diffMinutes < 1) return { label: 'Just now', full };
    if (diffMinutes < 60) return { label: `${diffMinutes}m ago`, full };
    const diffHours = Math.floor(diffMinutes / 60);
    if (diffHours < 24) return { label: `${diffHours}h ago`, full };
    const diffDays = Math.floor(diffHours / 24);
    if (diffDays < 7) return { label: `${diffDays}d ago`, full };
  }

  const sameYear = date.getFullYear() === now.getFullYear();
  const label = date.toLocaleDateString('en-US', sameYear
    ? { month: 'short', day: 'numeric' }
    : { month: 'short', day: 'numeric', year: 'numeric' });
  return { label, full };
};

type StatusPillTone = 'success' | 'error' | 'primary' | 'warning' | 'default';

const getStatusPresentation = (
  status: string,
): { label: string; tone: StatusPillTone } => {
  switch (status) {
    case 'completed':
      return { label: 'Ready', tone: 'success' };
    case 'failed':
      return { label: 'Failed', tone: 'error' };
    case 'processing':
    case 'parsing':
    case 'chunking':
    case 'embedding':
    case 'storing':
      return { label: 'Processing', tone: 'primary' };
    case 'partial':
      return { label: 'Partial', tone: 'warning' };
    default:
      return { label: 'Pending', tone: 'default' };
  }
};

const buildStatusTooltip = (document: DocumentSummary, rawStatus: string, label: string): string => {
  const parts: string[] = [];
  if (rawStatus !== label.toLowerCase() && rawStatus !== 'completed') {
    parts.push(`Stage: ${rawStatus}`);
  }
  if (typeof document.chunkCount === 'number' && Number.isFinite(document.chunkCount)) {
    parts.push(`${document.chunkCount.toLocaleString('en-US')} chunk${document.chunkCount === 1 ? '' : 's'}`);
  }
  if (typeof document.vectorCount === 'number' && Number.isFinite(document.vectorCount)) {
    parts.push(`${document.vectorCount.toLocaleString('en-US')} vector${document.vectorCount === 1 ? '' : 's'}`);
  }
  if (document.fileSize !== null && document.fileSize !== undefined) {
    parts.push(formatFileSize(document.fileSize));
  }
  return parts.length > 0 ? parts.join(' · ') : `Status: ${label}`;
};

const getPaperReferenceLabel = (document: DocumentSummary): string | null => {
  if (document.sourceProvenance) {
    return documentSourceReferenceLabel(document.sourceProvenance);
  }
  if (document.referenceLink) {
    return documentReferenceLinkLabel(document.referenceLink);
  }
  return null;
};

const buildSourceAndFilesPresentation = (
  document: DocumentSummary,
  providerConfig: DocumentSourceProviderConfiguration | null,
): {
  badgeLabel: string;
  tooltip: string;
  tone: 'primary' | 'success' | 'default';
  validFileCount: number | null;
} => {
  const source: DocumentSourceProvenance | null = document.sourceProvenance ?? null;
  const referenceLink = document.referenceLink ?? null;
  const validFileCount = isValidReadyFileCount(document.ready_file_count)
    ? document.ready_file_count
    : null;

  let shortSourceLabel: string;
  let fullSourceLabel: string;
  let tone: 'primary' | 'success' | 'default';

  if (source) {
    shortSourceLabel = resolveProviderShortLabelFromMetadata(source.providerMetadata)
      || documentSourceProviderLabel(source);
    fullSourceLabel = documentSourceProviderLabel(source);
    tone = 'primary';
  } else if (referenceLink) {
    const linkedBadgeLabel = resolveLinkedProviderBadgeLabel(referenceLink, providerConfig);
    shortSourceLabel = `Uploaded · ${linkedBadgeLabel}`;
    fullSourceLabel = `Uploaded PDF · ${linkedBadgeLabel}`;
    tone = 'success';
  } else {
    shortSourceLabel = 'Uploaded PDF';
    fullSourceLabel = 'Uploaded PDF · Not linked';
    tone = 'default';
  }

  let filesSummary: string | null = null;
  if (validFileCount !== null) {
    if (validFileCount === 0) {
      filesSummary = '0 files';
    } else if (validFileCount === 1) {
      filesSummary = 'Main';
    } else {
      filesSummary = `Main + ${(validFileCount - 1).toLocaleString('en-US')} supp`;
    }
  }

  const badgeLabel = filesSummary ? `${shortSourceLabel} · ${filesSummary}` : shortSourceLabel;
  const tooltipParts = [
    fullSourceLabel,
    validFileCount !== null ? filesCountAriaLabel(validFileCount) : null,
    document.fileSize !== null && document.fileSize !== undefined
      ? formatFileSize(document.fileSize)
      : null,
  ].filter(Boolean);

  return {
    badgeLabel,
    tooltip: tooltipParts.join(' · '),
    tone,
    validFileCount,
  };
};

const DeletingDocumentIdsContext = React.createContext<ReadonlySet<string>>(new Set());

interface DocumentRowActionsProps {
  summary: DocumentSummary;
  onViewDetails: (id: string) => void;
  onLoadForChat: (summary: DocumentSummary) => void;
  onDownload: (id: string) => void;
  onReembed: (id: string) => void;
  onEdit?: (summary: DocumentSummary) => void;
  onDeleteRequest: (summary: DocumentSummary, triggerElement: HTMLElement | null) => void;
}

const DocumentRowActions: React.FC<DocumentRowActionsProps> = ({
  summary,
  onViewDetails,
  onLoadForChat,
  onDownload,
  onReembed,
  onEdit,
  onDeleteRequest,
}) => {
  const navigate = useNavigate();
  const deletingDocumentIds = React.useContext(DeletingDocumentIdsContext);
  const [menuAnchorEl, setMenuAnchorEl] = useState<HTMLElement | null>(null);
  const [openingCuration, setOpeningCuration] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement | null>(null);

  const disableLoad = summary.embeddingStatus !== 'completed';
  const paperDisplayName = getPaperDisplayName(summary);
  const isRowBusy = isDocumentBusy(summary) || deletingDocumentIds.has(summary.id);
  const menuOpen = Boolean(menuAnchorEl);
  const relativeDate = formatRelativeDate(summary.creationDate);

  const closeMenu = () => {
    setMenuAnchorEl(null);
  };

  const handleOpenReviewAndCurate = async () => {
    closeMenu();
    if (disableLoad || openingCuration) {
      return;
    }
    setOpeningCuration(true);
    try {
      await openCurationWorkspace({
        documentId: summary.id,
        navigate,
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Failed to open the curation workspace.';
      const isRemovedFileRefusal =
        error instanceof CurationWorkspaceRequestError
        && error.code === RESULT_QUOTES_REMOVED_FILE_ERROR_CODE;
      emitGlobalToast({
        message: isRemovedFileRefusal ? message : `Review & Curate failed: ${message}`,
        severity: 'error',
      });
    } finally {
      setOpeningCuration(false);
    }
  };

  return (
    <Box
      sx={{
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: 1,
        width: '100%',
        minWidth: 0,
      }}
    >
      <Tooltip title={relativeDate.full}>
        <Typography
          variant="caption"
          noWrap
          sx={{
            color: 'text.secondary',
            fontSize: '0.75rem',
            minWidth: 0,
          }}
        >
          {relativeDate.label}
        </Typography>
      </Tooltip>

      <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexShrink: 0 }}>
        <Tooltip title={disableLoad ? 'Available once paper is ready' : 'Open in Chat'}>
          <span>
            <Button
              size="small"
              variant="outlined"
              startIcon={<FileOpen sx={{ fontSize: 16 }} />}
              onClick={() => onLoadForChat(summary)}
              disabled={disableLoad}
              sx={(theme) => ({
                ...getTactileButtonSx(theme),
                height: 28,
                minHeight: 28,
                px: 1,
              })}
            >
              Open in Chat
            </Button>
          </span>
        </Tooltip>

        <Tooltip title="More actions">
          <IconButton
            ref={menuButtonRef}
            size="small"
            aria-label={paperDisplayName ? `More actions for ${paperDisplayName}` : 'More actions'}
            aria-haspopup="menu"
            aria-expanded={menuOpen ? 'true' : undefined}
            onClick={(event) => setMenuAnchorEl(event.currentTarget)}
            sx={(theme) => ({
              ...getTactileIconButtonSx(theme),
              width: 28,
              height: 28,
              minHeight: 28,
            })}
          >
            <MoreHoriz sx={{ fontSize: 16 }} />
          </IconButton>
        </Tooltip>

        <Menu
          anchorEl={menuAnchorEl}
          open={menuOpen}
          onClose={closeMenu}
          anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
          transformOrigin={{ vertical: 'top', horizontal: 'right' }}
        >
          <MenuItem
            onClick={() => {
              closeMenu();
              onViewDetails(summary.id);
            }}
          >
            <ListItemIcon>
              <Visibility sx={{ fontSize: 16 }} />
            </ListItemIcon>
            <ListItemText>View Details</ListItemText>
          </MenuItem>

          <MenuItem
            disabled={disableLoad || openingCuration}
            onClick={() => void handleOpenReviewAndCurate()}
          >
            <ListItemIcon>
              {openingCuration ? (
                <CircularProgress size={16} color="inherit" />
              ) : (
                <RateReview sx={{ fontSize: 16 }} />
              )}
            </ListItemIcon>
            <ListItemText>Review &amp; Curate</ListItemText>
          </MenuItem>

          <MenuItem
            onClick={() => {
              closeMenu();
              onDownload(summary.id);
            }}
          >
            <ListItemIcon>
              <Download sx={{ fontSize: 16 }} />
            </ListItemIcon>
            <ListItemText>Download</ListItemText>
          </MenuItem>

          {onEdit && (
            <MenuItem
              disabled={isRowBusy}
              onClick={() => {
                closeMenu();
                onEdit(summary);
              }}
            >
              <ListItemIcon>
                <Edit sx={{ fontSize: 16 }} />
              </ListItemIcon>
              <ListItemText>Edit Metadata</ListItemText>
            </MenuItem>
          )}

          <MenuItem
            disabled={isRowBusy}
            onClick={() => {
              closeMenu();
              onReembed(summary.id);
            }}
          >
            <ListItemIcon>
              <Refresh sx={{ fontSize: 16 }} />
            </ListItemIcon>
            <ListItemText>Re-embed</ListItemText>
          </MenuItem>

          <Divider />

          <MenuItem
            disabled={isRowBusy}
            onClick={() => {
              closeMenu();
              onDeleteRequest(summary, menuButtonRef.current);
            }}
            sx={{
              color: 'error.main',
              '& .MuiListItemIcon-root': {
                color: 'error.main',
              },
            }}
          >
            <ListItemIcon>
              <Delete sx={{ fontSize: 16 }} />
            </ListItemIcon>
            <ListItemText>Delete</ListItemText>
          </MenuItem>
        </Menu>
      </Box>
    </Box>
  );
};

const DocumentList: React.FC<DocumentListProps> = ({
  documents,
  loading,
  totalCount,
  onDelete,
  onReembed,
  onRefresh,
  pipelineBusy = false,
  pipelineMessage,
  onPipelineStateChange,
  checkboxSelection = false,
  selectedIds,
  onSelectionChange,
  onMetadataUpdate,
  filterBar,
  showUploadControls = true,
  paginationModel: controlledPaginationModel,
  onPaginationModelChange,
  sortModel: controlledSortModel,
  onSortModelChange,
}) => {
  const extractionHealthQuery = usePdfExtractionHealth({ enabled: showUploadControls });
  const extractionHealth = extractionHealthQuery.data;
  const hasCuratorLinkedUpload = useMemo(
    () => documents.some((doc) => !doc.sourceProvenance && Boolean(doc.referenceLink)),
    [documents],
  );
  const providerConfigQuery = useQuery({
    queryKey: documentSourceProviderConfigQueryKey(),
    queryFn: ({ signal }) => fetchDocumentSourceProviderConfiguration({ signal }),
    enabled: hasCuratorLinkedUpload,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const providerConfig = providerConfigQuery.data ?? null;
  const { user } = useAuth();
  const preferenceUserId = user?.uid ?? null;

  const fileInputRef = useRef<HTMLInputElement>(null);
  const draggedColumnIdRef = useRef<string | null>(null);
  const documentsRef = useRef(documents);
  documentsRef.current = documents;
  const onReembedRef = useRef(onReembed);
  onReembedRef.current = onReembed;
  const deletingDocumentIdsRef = useRef<Set<string>>(new Set());
  const deleteConfirmConsumedRef = useRef(true);
  const deleteOpenerRef = useRef<HTMLElement | null>(null);
  const [internalPaginationModel, setInternalPaginationModel] = useState<DocumentPaginationModel>({
    page: 0,
    pageSize: 20,
  });
  const [internalSortModel, setInternalSortModel] = useState<DocumentSortModel>([]);
  const [internalSelectedIds, setInternalSelectedIds] = useState<string[]>([]);
  const [detailsDialogOpen, setDetailsDialogOpen] = useState(false);
  const [selectedDocumentId, setSelectedDocumentId] = useState<string | null>(null);
  const [detailsFocusSection, setDetailsFocusSection] = useState<'files' | null>(null);
  const [downloadDialogOpen, setDownloadDialogOpen] = useState(false);
  const [downloadDocumentId, setDownloadDocumentId] = useState<string | null>(null);
  const [editDialogOpen, setEditDialogOpen] = useState(false);
  const [editDocument, setEditDocument] = useState<DocumentSummary | null>(null);
  const [deletingDocumentIds, setDeletingDocumentIds] = useState<Set<string>>(() => new Set());
  const [deleteConfirmDocument, setDeleteConfirmDocument] = useState<DocumentSummary | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [layoutMenuAnchor, setLayoutMenuAnchor] = useState<HTMLElement | null>(null);
  const [tablePreferences, setTablePreferences] = useState<DocumentTablePreferences>(() => (
    loadDocumentTablePreferences(preferenceUserId, DOCUMENT_COLUMN_FIELDS)
  ));

  const paginationModel = controlledPaginationModel ?? internalPaginationModel;
  const sortModel = controlledSortModel ?? internalSortModel;
  const handlePaginationModelChange = onPaginationModelChange ?? setInternalPaginationModel;
  const handleSortModelChange = onSortModelChange ?? setInternalSortModel;
  const serverSorting = onSortModelChange !== undefined;
  const selectionIsControlled = selectedIds !== undefined;
  const selectedDocumentIds = selectedIds ?? internalSelectedIds;
  const handleSelectedIdsChange = React.useCallback((nextIds: string[]) => {
    if (!selectionIsControlled) {
      setInternalSelectedIds(nextIds);
    }
    onSelectionChange?.(nextIds);
  }, [onSelectionChange, selectionIsControlled]);

  React.useEffect(() => {
    setTablePreferences(loadDocumentTablePreferences(preferenceUserId, DOCUMENT_COLUMN_FIELDS));
  }, [preferenceUserId]);

  const updateTablePreferences = React.useCallback((
    update: (current: DocumentTablePreferences) => DocumentTablePreferences,
  ) => {
    setTablePreferences((current) => saveDocumentTablePreferences(
      preferenceUserId,
      update(current),
      DOCUMENT_COLUMN_FIELDS,
    ));
  }, [preferenceUserId]);

  const handleColumnVisibilityModelChange = React.useCallback((
    updater: Updater<ColumnVisibilityState>,
  ) => {
    updateTablePreferences((current) => normalizeDocumentTablePreferences({
      ...current,
      columnVisibilityModel: applyUpdater(updater, current.columnVisibilityModel),
    }, DOCUMENT_COLUMN_FIELDS));
  }, [updateTablePreferences]);

  const handleColumnOrderChange = React.useCallback((updater: Updater<string[]>) => {
    updateTablePreferences((current) => normalizeDocumentTablePreferences({
      ...current,
      columnOrder: applyUpdater(updater, current.columnOrder).filter(
        (field) => field !== DOCUMENT_SELECTION_COLUMN_ID,
      ),
    }, DOCUMENT_COLUMN_FIELDS));
  }, [updateTablePreferences]);

  const handleColumnSizingChange = React.useCallback((updater: Updater<ColumnSizingState>) => {
    updateTablePreferences((current) => normalizeDocumentTablePreferences({
      ...current,
      columnSizing: applyUpdater(updater, current.columnSizing),
    }, DOCUMENT_COLUMN_FIELDS));
  }, [updateTablePreferences]);

  const handleDensityChange = React.useCallback((density: DocumentTableDensity | null) => {
    if (!density) {
      return;
    }
    updateTablePreferences((current) => ({ ...current, density }));
  }, [updateTablePreferences]);

  const handleToggleColumnVisibility = React.useCallback((field: string) => {
    updateTablePreferences((current) => {
      const columnVisibilityModel = { ...current.columnVisibilityModel };
      if (columnVisibilityModel[field] === false) {
        delete columnVisibilityModel[field];
      } else {
        columnVisibilityModel[field] = false;
      }
      return normalizeDocumentTablePreferences({
        ...current,
        columnVisibilityModel,
      }, DOCUMENT_COLUMN_FIELDS);
    });
  }, [updateTablePreferences]);

  const handleMoveColumn = React.useCallback((field: string, offset: -1 | 1) => {
    updateTablePreferences((current) => {
      const oldIndex = current.columnOrder.indexOf(field);
      return {
        ...current,
        columnOrder: reorderDocumentTableColumns(
          current.columnOrder,
          field,
          oldIndex,
          oldIndex + offset,
        ),
      };
    });
  }, [updateTablePreferences]);

  const handleDropColumn = React.useCallback((field: string, targetField: string) => {
    updateTablePreferences((current) => {
      const oldIndex = current.columnOrder.indexOf(field);
      const targetIndex = current.columnOrder.indexOf(targetField);
      if (oldIndex < 0 || targetIndex < 0) {
        return current;
      }
      return {
        ...current,
        columnOrder: reorderDocumentTableColumns(
          current.columnOrder,
          field,
          oldIndex,
          targetIndex,
        ),
      };
    });
  }, [updateTablePreferences]);

  const handleResetTableLayout = React.useCallback(() => {
    clearDocumentTablePreferences(preferenceUserId);
    setTablePreferences(defaultDocumentTablePreferences(DOCUMENT_COLUMN_FIELDS));
  }, [preferenceUserId]);

  const liveSelectedDocument = React.useMemo(() => {
    if (!selectedDocumentId) {
      return null;
    }
    return documents.find((doc) => doc.id === selectedDocumentId) ?? null;
  }, [documents, selectedDocumentId]);

  const extractionHealthy = extractionHealth?.status === 'healthy';
  const uploadBlockedByExtraction =
    showUploadControls && (
      extractionHealthQuery.isError ||
      (extractionHealth != null && !extractionHealthy)
    );

  const uploadBlockedReason =
    extractionHealthQuery.isError
      ? 'Unable to reach PDF extraction service.'
      : extractionHealth && !extractionHealthy
        ? extractionHealth.error || 'PDF extraction service is not healthy.'
        : null;

  const handleViewDetails = React.useCallback((id: string) => {
    setDetailsFocusSection(null);
    setSelectedDocumentId(id);
    setDetailsDialogOpen(true);
  }, []);

  const handleCloseDetails = () => {
    setDetailsDialogOpen(false);
    setSelectedDocumentId(null);
    setDetailsFocusSection(null);
  };

  const handleOpenDownload = React.useCallback((id: string) => {
    setDownloadDocumentId(id);
    setDownloadDialogOpen(true);
  }, []);

  const handleCloseDownload = () => {
    setDownloadDialogOpen(false);
    setDownloadDocumentId(null);
  };

  const handleOpenFilesInDetails = React.useCallback((id: string) => {
    setDownloadDialogOpen(false);
    setDownloadDocumentId(null);
    setDetailsFocusSection('files');
    setSelectedDocumentId(id);
    setDetailsDialogOpen(true);
  }, []);

  const handleOpenEdit = React.useCallback((summary: DocumentSummary) => {
    setEditDocument(summary);
    setEditDialogOpen(true);
  }, []);

  const executeDocumentDelete = React.useCallback(async (documentId: string) => {
    if (deletingDocumentIdsRef.current.has(documentId)) {
      return;
    }
    setDeleteError(null);
    deletingDocumentIdsRef.current.add(documentId);
    setDeletingDocumentIds((previous) => {
      const next = new Set(previous);
      next.add(documentId);
      return next;
    });
    try {
      await onDelete(documentId);
    } finally {
      deletingDocumentIdsRef.current.delete(documentId);
      setDeletingDocumentIds((previous) => {
        if (!previous.has(documentId)) {
          return previous;
        }
        const next = new Set(previous);
        next.delete(documentId);
        return next;
      });
    }
  }, [onDelete]);

  const restoreDeleteOpenerFocus = React.useCallback(() => {
    const opener = deleteOpenerRef.current;
    if (opener && opener.isConnected) {
      window.setTimeout(() => {
        if (opener.isConnected) {
          opener.focus();
        }
      }, 0);
    }
  }, []);

  const handleOpenDeleteConfirm = React.useCallback((
    summary: DocumentSummary,
    triggerElement: HTMLElement | null,
  ) => {
    if (isDocumentBusy(summary) || deletingDocumentIdsRef.current.has(summary.id)) {
      return;
    }
    deleteOpenerRef.current = triggerElement;
    deleteConfirmConsumedRef.current = false;
    setDeleteError(null);
    setDeleteConfirmDocument(summary);
  }, []);

  const handleCancelDelete = React.useCallback(() => {
    if (deleteConfirmDocument && deletingDocumentIdsRef.current.has(deleteConfirmDocument.id)) {
      return;
    }
    deleteConfirmConsumedRef.current = true;
    setDeleteError(null);
    setDeleteConfirmDocument(null);
    restoreDeleteOpenerFocus();
  }, [deleteConfirmDocument, restoreDeleteOpenerFocus]);

  const handleConfirmDelete = React.useCallback(async () => {
    if (deleteConfirmConsumedRef.current || !deleteConfirmDocument) {
      return;
    }
    const targetId = deleteConfirmDocument.id;
    const currentDocument = documentsRef.current.find((doc) => doc.id === targetId);
    if (!currentDocument || isDocumentBusy(currentDocument) || deletingDocumentIdsRef.current.has(targetId)) {
      return;
    }
    deleteConfirmConsumedRef.current = true;
    setDeleteError(null);
    let failed = false;
    try {
      await executeDocumentDelete(targetId);
    } catch (error) {
      failed = true;
      const message = error instanceof Error ? error.message : 'Failed to delete document';
      setDeleteError(message);
    } finally {
      setDeleteConfirmDocument((current) => (current?.id === targetId ? null : current));
      if (failed) {
        restoreDeleteOpenerFocus();
      }
    }
  }, [deleteConfirmDocument, executeDocumentDelete, restoreDeleteOpenerFocus]);

  const liveDeleteConfirmDocument = React.useMemo(() => {
    if (!deleteConfirmDocument) {
      return null;
    }
    return documents.find((doc) => doc.id === deleteConfirmDocument.id) ?? null;
  }, [deleteConfirmDocument, documents]);

  const isSelectedDocumentDeleting =
    selectedDocumentId !== null && deletingDocumentIds.has(selectedDocumentId);
  const isSelectedDocumentIneligible =
    detailsDialogOpen
    && selectedDocumentId !== null
    && !isSelectedDocumentDeleting
    && (liveSelectedDocument === null || isDocumentBusy(liveSelectedDocument));

  const isDeleteConfirmDeleting =
    deleteConfirmDocument !== null && deletingDocumentIds.has(deleteConfirmDocument.id);
  const isDeleteConfirmIneligible =
    deleteConfirmDocument !== null
    && !isDeleteConfirmDeleting
    && (liveDeleteConfirmDocument === null || isDocumentBusy(liveDeleteConfirmDocument));

  const toDocumentSummary = React.useCallback(
    (doc: DocumentSummary | null): DocumentSummary | undefined => {
      if (!doc) {
        return undefined;
      }
      return doc;
    },
    [],
  );

  const loadDocumentForChat = useLoadDocumentForChat();
  const loadDocumentForChatRef = useRef(loadDocumentForChat);
  loadDocumentForChatRef.current = loadDocumentForChat;
  const handleLoadFromTable = React.useCallback((summary: DocumentSummary) => {
    loadDocumentForChatRef.current({ id: summary.id, filename: summary.filename });
  }, []);
  const handleReembedRow = React.useCallback((id: string) => {
    onReembedRef.current(id);
  }, []);
  const hasMetadataUpdate = Boolean(onMetadataUpdate);

  const handleUploadClick = () => {
    fileInputRef.current?.click();
  };

  const notifyBackgroundProcessingStarted = React.useCallback(() => {
    emitGlobalToast({
      message: PDF_BACKGROUND_PROCESSING_TOAST,
      severity: 'info',
      autoHideDurationMs: PDF_BACKGROUND_PROCESSING_TOAST_AUTO_HIDE_MS,
      anchorOrigin: { vertical: 'bottom', horizontal: 'left' },
    });
  }, []);

  const uploadDocumentFile = React.useCallback(async (file: File): Promise<string> => {
    return uploadPdfDocument(file);
  }, []);

  const uploadMultipleFiles = React.useCallback(
    async (files: File[]) => {
      const total = files.length;
      let succeeded = 0;
      const failures: string[] = [];
      onPipelineStateChange?.(true, `Uploading ${total} PDFs...`);

      for (let index = 0; index < total; index += 1) {
        const file = files[index];
        onPipelineStateChange?.(true, `Uploading ${index + 1}/${total}: ${file.name}`);

        try {
          await uploadDocumentFile(file);
          succeeded += 1;
        } catch (error) {
          const message = error instanceof Error ? error.message : 'Upload failed';
          failures.push(`${file.name}: ${message}`);
        }
      }

      if (succeeded > 0) {
        notifyBackgroundProcessingStarted();
      }

      onRefresh();
      onPipelineStateChange?.(false);

      if (failures.length > 0) {
        const preview = failures.slice(0, 2).join(' | ');
        const overflow = failures.length > 2 ? ` (+${failures.length - 2} more)` : '';
        window.alert(`Queued ${succeeded}/${total} PDFs. Failed ${failures.length}: ${preview}${overflow}`);
      }
    },
    [notifyBackgroundProcessingStarted, onPipelineStateChange, onRefresh, uploadDocumentFile],
  );

  const uploadSingleFile = React.useCallback(async (file: File) => {
    onPipelineStateChange?.(true, `Uploading “${file.name}”…`);

    try {
      await uploadDocumentFile(file);
      notifyBackgroundProcessingStarted();
      onRefresh();
    } catch (error) {
      console.error('Error uploading file:', error);
      const errorMessage = error instanceof Error ? error.message : 'Failed to upload file';
      window.alert(errorMessage);
    } finally {
      onPipelineStateChange?.(false);
    }
  }, [notifyBackgroundProcessingStarted, onPipelineStateChange, onRefresh, uploadDocumentFile]);

  const handleFileSelect = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const selectedFiles = Array.from(event.target.files ?? []);
    if (selectedFiles.length === 0) {
      return;
    }

    const validation = validatePdfSelection(selectedFiles, { allowMultiple: true });
    if (!validation.ok) {
      alert(validation.error ?? 'Please select PDF files only');
      if (event.target) {
        event.target.value = '';
      }
      return;
    }

    if (validation.files.length === 1) {
      await uploadSingleFile(validation.files[0]);
    } else {
      await uploadMultipleFiles(validation.files);
    }

    if (event.target) {
      event.target.value = '';
    }
  };

  const columns = useMemo(() => documentColumnHelper.columns([
    ...(checkboxSelection ? [documentColumnHelper.display({
      id: DOCUMENT_SELECTION_COLUMN_ID,
      header: ({ table }) => (
        <Checkbox
          size="small"
          checked={table.getIsAllPageRowsSelected()}
          indeterminate={table.getIsSomePageRowsSelected() && !table.getIsAllPageRowsSelected()}
          onChange={table.getToggleAllPageRowsSelectedHandler()}
          slotProps={{
            input: { 'aria-label': 'Select all documents on this page' },
          }}
        />
      ),
      cell: ({ row }) => (
        <Checkbox
          size="small"
          checked={row.getIsSelected()}
          disabled={!row.getCanSelect()}
          onClick={row.getToggleSelectedHandler()}
          onChange={() => undefined}
          slotProps={{
            input: { 'aria-label': `Select ${row.original.filename}` },
          }}
        />
      ),
      size: 44,
      minSize: 44,
      maxSize: 44,
      enableHiding: false,
      enableResizing: false,
      enableSorting: false,
    })] : []),
    documentColumnHelper.accessor('filename', {
      id: 'filename',
      header: 'Paper',
      size: 380,
      minSize: 220,
      sortFn: (rowA, rowB, columnId) => compareTextValues(
        rowA.getValue(columnId),
        rowB.getValue(columnId),
      ),
      cell: ({ row }) => {
        const document = row.original;
        const trimmedTitle = document.title?.trim() || '';
        const primaryLine = trimmedTitle || document.filename;
        const referenceLabel = getPaperReferenceLabel(document);
        const secondaryParts = trimmedTitle
          ? [referenceLabel, document.filename].filter(Boolean)
          : [referenceLabel].filter(Boolean);
        const secondaryLine = secondaryParts.join(' · ');

        return (
          <Stack spacing={0.25} sx={{ minWidth: 0 }}>
            <Tooltip title={primaryLine} enterDelay={400}>
              <Typography
                variant="body2"
                noWrap
                sx={{
                  fontWeight: 600,
                  color: 'text.primary',
                  lineHeight: 1.35,
                }}
              >
                {primaryLine}
              </Typography>
            </Tooltip>
            {secondaryLine && (
              <Tooltip title={secondaryLine} enterDelay={400}>
                <Typography
                  variant="caption"
                  noWrap
                  sx={(theme) => ({
                    fontFamily: theme.typography.monoFontFamily,
                    color: 'text.secondary',
                    fontSize: '0.75rem',
                    lineHeight: 1.3,
                  })}
                >
                  {secondaryLine}
                </Typography>
              </Tooltip>
            )}
          </Stack>
        );
      },
    }),
    documentColumnHelper.display({
      id: 'sourceAndFiles',
      header: 'Source & Files',
      size: 200,
      minSize: 150,
      enableSorting: false,
      cell: ({ row }) => {
        const { badgeLabel, tooltip, tone, validFileCount } = buildSourceAndFilesPresentation(
          row.original,
          providerConfig,
        );

        return (
          <Box sx={{ display: 'inline-flex', alignItems: 'center', maxWidth: '100%' }}>
            <Tooltip title={tooltip}>
              <Chip
                label={badgeLabel}
                size="small"
                variant="outlined"
                sx={(theme) => {
                  const isDark = theme.palette.mode === 'dark';
                  const basePillSx = {
                    borderRadius: '999px',
                    height: 24,
                    maxWidth: '100%',
                    fontSize: '0.75rem',
                    fontWeight: 500,
                    cursor: 'default',
                  };
                  if (tone === 'primary') {
                    return {
                      ...basePillSx,
                      borderColor: alpha(theme.palette.primary.main, isDark ? 0.4 : 0.35),
                      bgcolor: alpha(theme.palette.primary.main, isDark ? 0.14 : 0.08),
                      color: isDark ? theme.palette.primary.light : theme.palette.primary.dark,
                    };
                  }
                  if (tone === 'success') {
                    return {
                      ...basePillSx,
                      borderColor: alpha(theme.palette.success.main, isDark ? 0.4 : 0.35),
                      bgcolor: alpha(theme.palette.success.main, isDark ? 0.14 : 0.08),
                      color: isDark ? theme.palette.success.light : theme.palette.success.dark,
                    };
                  }
                  return {
                    ...basePillSx,
                    borderColor: theme.palette.divider,
                    bgcolor: isDark
                      ? alpha(theme.palette.common.white, 0.05)
                      : alpha(theme.palette.text.primary, 0.04),
                    color: theme.palette.text.secondary,
                  };
                }}
              />
            </Tooltip>
            {validFileCount !== null && (
              <Box component="span" sx={VISUALLY_HIDDEN_SX}>
                {filesCountAriaLabel(validFileCount)}
              </Box>
            )}
          </Box>
        );
      },
    }),
    documentColumnHelper.accessor('processingStatus', {
      id: 'processingStatus',
      header: 'Status',
      size: 120,
      minSize: 100,
      enableSorting: false,
      cell: ({ row }) => {
        const document = row.original;
        const rawStatus = documentDisplayStatus(document);
        const { label, tone } = getStatusPresentation(rawStatus);
        const tooltipText = buildStatusTooltip(document, rawStatus, label);

        return (
          <Stack spacing={0.25} sx={{ minWidth: 0 }}>
            <Tooltip title={tooltipText}>
              <Box
                component="span"
                data-status={rawStatus}
                data-status-tone={tone}
                sx={(theme) => {
                  const isDark = theme.palette.mode === 'dark';
                  const paletteColor = tone === 'default'
                    ? theme.palette.text.secondary
                    : theme.palette[tone].main;
                  const textColor = tone === 'default'
                    ? theme.palette.text.secondary
                    : isDark
                      ? theme.palette[tone].light
                      : theme.palette[tone].dark;
                  return {
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 0.625,
                    alignSelf: 'flex-start',
                    height: 24,
                    px: 1,
                    borderRadius: '999px',
                    border: `1px solid ${alpha(paletteColor, isDark ? 0.38 : 0.3)}`,
                    bgcolor: alpha(paletteColor, isDark ? 0.14 : 0.09),
                    color: textColor,
                    fontSize: '0.75rem',
                    fontWeight: 500,
                    lineHeight: 1.2,
                    whiteSpace: 'nowrap',
                    cursor: 'default',
                  };
                }}
              >
                <Box
                  aria-hidden="true"
                  component="span"
                  sx={(theme) => ({
                    width: 6,
                    height: 6,
                    borderRadius: '50%',
                    flexShrink: 0,
                    bgcolor: tone === 'default'
                      ? theme.palette.text.secondary
                      : theme.palette[tone].main,
                  })}
                />
                {label}
              </Box>
            </Tooltip>
            {document.errorMessage && (
              <Tooltip title={document.errorMessage}>
                <Typography variant="caption" color="error" noWrap sx={{ fontSize: '0.6875rem' }}>
                  {document.errorMessage}
                </Typography>
              </Tooltip>
            )}
          </Stack>
        );
      },
    }),
    documentColumnHelper.accessor('creationDate', {
      id: 'creationDate',
      header: 'Updated & Actions',
      size: 276,
      minSize: 248,
      sortFn: (rowA, rowB, columnId) => compareDateValues(
        rowA.getValue(columnId),
        rowB.getValue(columnId),
      ),
      sortUndefined: false,
      cell: ({ row }) => (
        <DocumentRowActions
          summary={row.original}
          onViewDetails={handleViewDetails}
          onLoadForChat={handleLoadFromTable}
          onDownload={handleOpenDownload}
          onReembed={handleReembedRow}
          onEdit={hasMetadataUpdate ? handleOpenEdit : undefined}
          onDeleteRequest={handleOpenDeleteConfirm}
        />
      ),
    }),
  ]), [
    checkboxSelection,
    handleLoadFromTable,
    handleOpenDeleteConfirm,
    handleOpenDownload,
    handleOpenEdit,
    handleReembedRow,
    handleViewDetails,
    hasMetadataUpdate,
    providerConfig,
  ]);

  const tanStackSorting = useMemo(() => toTanStackSorting(sortModel), [sortModel]);
  const rowSelection = useMemo(
    () => toRowSelection(selectedDocumentIds),
    [selectedDocumentIds],
  );
  const tanStackPagination = useMemo<PaginationState>(() => ({
    pageIndex: paginationModel.page,
    pageSize: paginationModel.pageSize,
  }), [paginationModel.page, paginationModel.pageSize]);

  const handleSortingChange = React.useCallback((updater: Updater<SortingState>) => {
    handleSortModelChange(fromTanStackSorting(applyUpdater(updater, tanStackSorting)));
  }, [handleSortModelChange, tanStackSorting]);

  const handlePaginationChange = React.useCallback((updater: Updater<PaginationState>) => {
    const next = applyUpdater(updater, tanStackPagination);
    handlePaginationModelChange({ page: next.pageIndex, pageSize: next.pageSize });
  }, [handlePaginationModelChange, tanStackPagination]);

  const handleRowSelectionChange = React.useCallback((updater: Updater<RowSelectionState>) => {
    const next = applyUpdater(updater, rowSelection);
    handleSelectedIdsChange(Object.keys(next).filter((id) => next[id]));
  }, [handleSelectedIdsChange, rowSelection]);

  const table = useTable({
    features: DOCUMENT_TABLE_FEATURES,
    columns,
    data: documents,
    defaultColumn: {
      maxSize: 800,
    },
    getRowId: (document) => document.id,
    state: {
      columnOrder: checkboxSelection
        ? [DOCUMENT_SELECTION_COLUMN_ID, ...tablePreferences.columnOrder]
        : tablePreferences.columnOrder,
      columnSizing: tablePreferences.columnSizing,
      columnVisibility: tablePreferences.columnVisibilityModel,
      pagination: tanStackPagination,
      rowSelection,
      sorting: tanStackSorting,
    },
    onColumnOrderChange: handleColumnOrderChange,
    onColumnSizingChange: handleColumnSizingChange,
    onColumnVisibilityChange: handleColumnVisibilityModelChange,
    onPaginationChange: handlePaginationChange,
    onRowSelectionChange: handleRowSelectionChange,
    onSortingChange: handleSortingChange,
    columnResizeMode: 'onEnd',
    enableMultiSort: false,
    enableSortingRemoval: false,
    manualPagination: true,
    manualSorting: serverSorting,
    rowCount: totalCount,
    sortDescFirst: false,
  });

  const hasCustomTablePreferences = hasCustomDocumentTablePreferences(
    tablePreferences,
    DOCUMENT_COLUMN_FIELDS,
  );
  const hasCustomColumnSizing = Object.keys(tablePreferences.columnSizing).length > 0;
  const columnLabels = new Map<string, string>(
    DOCUMENT_COLUMN_OPTIONS.map(({ field, label }) => [field, label]),
  );

  const hasDocuments = documents.length > 0;

  return (
    <Box
      sx={{
        flex: '1 1 auto',
        minHeight: 0,
        width: '100%',
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
        position: 'relative',
      }}
    >
      {showUploadControls && (
        <>
          <Stack
            direction={{ xs: 'column', sm: 'row' }}
            spacing={1}
            sx={{
              alignItems: { xs: 'stretch', sm: 'center' },
              justifyContent: 'space-between',
              mb: 1.5,
            }}
          >
            {extractionHealthQuery.isLoading ? (
              <Alert severity="info" sx={{ flex: 1 }}>
                Checking PDF extraction service health…
              </Alert>
            ) : extractionHealthQuery.isError ? (
              <Alert severity="error" sx={{ flex: 1 }}>
                Unable to reach PDF extraction service: {(extractionHealthQuery.error as Error).message}
              </Alert>
            ) : extractionHealth ? (
              <Alert
                severity={
                  extractionHealth.status === 'healthy'
                    ? 'success'
                    : extractionHealth.status === 'degraded'
                      ? 'warning'
                      : 'error'
                }
                sx={{ flex: 1 }}
              >
                PDF extraction service: {extractionHealth.status}
                {extractionHealth.last_checked && (
                  <Typography component="span" variant="caption" sx={{ ml: 1 }}>
                    · Checked {new Date(extractionHealth.last_checked).toLocaleTimeString()}
                  </Typography>
                )}
                {extractionHealth.error && extractionHealth.status !== 'healthy' && (
                  <Typography component="span" variant="caption" sx={{ ml: 1 }}>
                    ({extractionHealth.error})
                  </Typography>
                )}
              </Alert>
            ) : (
              <Alert severity="warning" sx={{ flex: 1 }}>
                PDF extraction service status unavailable.
              </Alert>
            )}

            <Button
              size="small"
              variant="outlined"
              onClick={() => extractionHealthQuery.refetch()}
              disabled={extractionHealthQuery.isFetching}
              startIcon={extractionHealthQuery.isFetching ? <CircularProgress size={14} /> : undefined}
              sx={tactileButtonSx}
            >
              Refresh Status
            </Button>
          </Stack>

          {uploadBlockedReason && (
            <Alert severity="error" sx={{ mb: 1.5 }}>
              {uploadBlockedReason}
            </Alert>
          )}
        </>
      )}

      <Box
        sx={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1.5,
          borderBottom: filterBar ? 1 : 0,
          borderColor: 'divider',
          mb: 1.5,
        }}
      >
        {filterBar}

        <Stack
          direction="row"
          useFlexGap
          spacing={0.75}
          sx={{
            alignItems: 'center',
            flexWrap: 'wrap',
            flexShrink: 0,
            py: filterBar ? 0.5 : 0,
          }}
        >
          {showUploadControls && (
            <Button
              size="small"
              variant="contained"
              startIcon={<CloudUpload sx={{ fontSize: 16 }} />}
              onClick={handleUploadClick}
              disabled={loading || pipelineBusy || uploadBlockedByExtraction}
            >
              Upload documents
            </Button>
          )}
          <Tooltip title="Refresh documents">
            <span>
              <IconButton
                size="small"
                aria-label="Refresh"
                onClick={onRefresh}
                disabled={loading || pipelineBusy}
                sx={tactileIconButtonSx}
              >
                <Refresh sx={{ fontSize: 16 }} />
              </IconButton>
            </span>
          </Tooltip>
          <Button
            size="small"
            variant="outlined"
            startIcon={<ViewColumn sx={{ fontSize: 16 }} />}
            onClick={(event) => setLayoutMenuAnchor(event.currentTarget)}
            aria-controls={layoutMenuAnchor ? 'documents-table-layout-menu' : undefined}
            aria-haspopup="dialog"
            aria-expanded={layoutMenuAnchor ? 'true' : undefined}
            sx={tactileButtonSx}
          >
            Table layout
          </Button>
          <Tooltip title="Reset table layout">
            <span>
              <IconButton
                size="small"
                aria-label="Reset table layout"
                onClick={handleResetTableLayout}
                disabled={!hasCustomTablePreferences}
                sx={tactileIconButtonSx}
              >
                <RestartAlt sx={{ fontSize: 16 }} />
              </IconButton>
            </span>
          </Tooltip>
          <Popover
            id="documents-table-layout-menu"
            anchorEl={layoutMenuAnchor}
            open={Boolean(layoutMenuAnchor)}
            onClose={() => setLayoutMenuAnchor(null)}
            anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
            transformOrigin={{ vertical: 'top', horizontal: 'right' }}
            slotProps={{
              paper: { role: 'dialog', 'aria-label': 'Documents table layout' },
            }}
          >
            <Box sx={{ px: 2, pt: 1.5 }}>
              <Typography
                variant="caption"
                sx={{
                  color: 'text.secondary',
                  display: 'block',
                  mb: 0.75,
                }}
              >
                Row density
              </Typography>
              <ToggleButtonGroup
                exclusive
                size="small"
                value={tablePreferences.density}
                onChange={(_event, density: DocumentTableDensity | null) => handleDensityChange(density)}
                aria-label="Documents table row density"
                fullWidth
              >
                <ToggleButton value="compact" aria-label="Compact row density">
                  Compact
                </ToggleButton>
                <ToggleButton value="standard" aria-label="Standard row density">
                  Standard
                </ToggleButton>
              </ToggleButtonGroup>
            </Box>
            <List
              dense
              aria-label="Documents table columns"
              sx={{ minWidth: 300 }}
            >
              {tablePreferences.columnOrder.map((field, index) => {
                const label = columnLabels.get(field) ?? field;
                const visible = tablePreferences.columnVisibilityModel[field] !== false;
                return (
                  <ListItem key={field}>
                    <Checkbox
                      checked={visible}
                      size="small"
                      autoFocus={index === 0}
                      onChange={() => handleToggleColumnVisibility(field)}
                      slotProps={{
                        input: { 'aria-label': `Show ${label} column` },
                      }}
                    />
                    <ListItemText primary={label} />
                    <Tooltip title="Move earlier">
                      <span>
                        <IconButton
                          size="small"
                          aria-label={`Move ${label} column earlier`}
                          disabled={index === 0}
                          onClick={() => {
                            handleMoveColumn(field, -1);
                          }}
                        >
                          <ArrowUpward sx={{ fontSize: 16 }} />
                        </IconButton>
                      </span>
                    </Tooltip>
                    <Tooltip title="Move later">
                      <span>
                        <IconButton
                          size="small"
                          aria-label={`Move ${label} column later`}
                          disabled={index === tablePreferences.columnOrder.length - 1}
                          onClick={() => {
                            handleMoveColumn(field, 1);
                          }}
                        >
                          <ArrowDownward sx={{ fontSize: 16 }} />
                        </IconButton>
                      </span>
                    </Tooltip>
                  </ListItem>
                );
              })}
            </List>
          </Popover>
          {pipelineBusy && (
            <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
              <CircularProgress size={16} thickness={5} />
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                {pipelineMessage || 'Processing in progress.'}
              </Typography>
            </Stack>
          )}
          {showUploadControls && (
            <input
              ref={fileInputRef}
              type="file"
              accept=".pdf"
              multiple
              style={{ display: 'none' }}
              onChange={handleFileSelect}
            />
          )}
        </Stack>
      </Box>

      {deleteError && (
        <Alert severity="error" onClose={() => setDeleteError(null)} sx={{ mb: 1.5 }}>
          {deleteError}
        </Alert>
      )}

      <Box
        data-testid="documents-table-scroll-region"
        sx={{
          flex: hasDocuments ? '1 1 0' : '0 0 auto',
          minHeight: 0,
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        {!hasDocuments ? (
          <TableContainer
            component={Paper}
            variant="outlined"
            sx={{ maxWidth: '100%', overflowX: 'hidden', borderRadius: '8px' }}
          >
            {loading && <LinearProgress />}
            <Table size="small" sx={{ tableLayout: 'fixed', width: '100%' }}>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: '44%' }}>Paper</TableCell>
                  <TableCell sx={{ width: '20%' }}>Source &amp; Files</TableCell>
                  <TableCell sx={{ width: '12%' }}>Status</TableCell>
                  <TableCell sx={{ width: '24%' }}>Updated &amp; Actions</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                <TableRow>
                  <TableCell colSpan={4} align="center" sx={{ py: 4 }}>
                    <Stack
                      direction="row"
                      spacing={1}
                      sx={{
                        alignItems: 'center',
                        justifyContent: 'center',
                      }}
                    >
                      {loading && <CircularProgress size={16} />}
                      <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                        {loading
                          ? 'Loading documents…'
                          : showUploadControls
                            ? 'No documents yet. Upload a PDF to get started.'
                            : 'No library documents yet.'}
                      </Typography>
                    </Stack>
                  </TableCell>
                </TableRow>
              </TableBody>
            </Table>
          </TableContainer>
        ) : (
          <Paper
            variant="outlined"
            data-testid="documents-table-root"
            data-sorting-mode={serverSorting ? 'server' : 'client'}
            data-pagination-mode="server"
            data-filter-mode="server"
            data-row-count={totalCount}
            data-loading={loading}
            data-page={paginationModel.page}
            data-page-size={paginationModel.pageSize}
            sx={{
              display: 'flex',
              flexDirection: 'column',
              height: '100%',
              minHeight: 0,
              overflow: 'hidden',
              borderRadius: '8px',
            }}
          >
            {loading && <LinearProgress sx={{ flexShrink: 0 }} />}
            <TableContainer
              data-testid="documents-table-scroller"
              sx={{ flex: '1 1 auto', minHeight: 0, overflow: 'auto' }}
            >
              <Table
                stickyHeader
                size="small"
                aria-label="Documents table"
                sx={{
                  tableLayout: 'fixed',
                  minWidth: '100%',
                  width: hasCustomColumnSizing ? table.getTotalSize() : '100%',
                }}
              >
                <TableHead>
                  {table.getHeaderGroups().map((headerGroup) => (
                    <TableRow key={headerGroup.id}>
                      {headerGroup.headers.map((header) => {
                        const columnId = header.column.id;
                        const isSelectionColumn = columnId === DOCUMENT_SELECTION_COLUMN_ID;
                        const isFlexiblePaperColumn = columnId === 'filename' && !hasCustomColumnSizing;
                        const sorted = header.column.getIsSorted();
                        const canSort = header.column.getCanSort();
                        const canResize = header.column.getCanResize();
                        const columnLabel = columnLabels.get(columnId) ?? columnId;
                        return (
                          <TableCell
                            key={header.id}
                            component="th"
                            scope="col"
                            onDragOver={(event) => {
                              if (!isSelectionColumn) event.preventDefault();
                            }}
                            onDrop={(event) => {
                              event.preventDefault();
                              const draggedColumnId = draggedColumnIdRef.current
                                ?? event.dataTransfer.getData('text/plain');
                              if (draggedColumnId && !isSelectionColumn && draggedColumnId !== columnId) {
                                handleDropColumn(draggedColumnId, columnId);
                              }
                              draggedColumnIdRef.current = null;
                            }}
                            onDragEnd={() => {
                              draggedColumnIdRef.current = null;
                            }}
                            aria-label={isSelectionColumn ? undefined : columnLabel}
                            aria-sort={sorted === 'asc' ? 'ascending' : sorted === 'desc' ? 'descending' : undefined}
                            title={isSelectionColumn ? undefined : `Drag ${columnLabel} to reorder. Use Table layout for keyboard reordering.`}
                            sx={{
                              position: 'relative',
                              width: isFlexiblePaperColumn ? 'auto' : header.getSize(),
                              minWidth: header.column.columnDef.minSize,
                              maxWidth: isFlexiblePaperColumn ? undefined : header.column.columnDef.maxSize,
                              bgcolor: 'background.paper',
                              borderBottomColor: 'divider',
                              px: isSelectionColumn ? 0.5 : 1.5,
                              py: 1,
                              fontSize: '0.75rem',
                              fontWeight: 600,
                              color: 'text.secondary',
                              textAlign: 'left',
                              userSelect: 'none',
                            }}
                          >
                            {!isSelectionColumn && (
                              <Box
                                component="span"
                                draggable
                                aria-label={`Drag ${columnLabel} column`}
                                title={`Drag ${columnLabel} to reorder`}
                                onClick={(event) => event.stopPropagation()}
                                onDragStart={(event) => {
                                  draggedColumnIdRef.current = columnId;
                                  event.dataTransfer.effectAllowed = 'move';
                                  event.dataTransfer.setData('text/plain', columnId);
                                }}
                                onDragEnd={() => {
                                  draggedColumnIdRef.current = null;
                                }}
                                sx={{
                                  display: 'inline-block',
                                  width: 10,
                                  height: 16,
                                  mr: 0.5,
                                  verticalAlign: 'middle',
                                  cursor: 'grab',
                                  backgroundImage: 'radial-gradient(circle, currentColor 1px, transparent 1.5px)',
                                  backgroundSize: '4px 4px',
                                  backgroundPosition: 'center',
                                  opacity: 0.4,
                                }}
                              />
                            )}
                            {header.isPlaceholder ? null : canSort ? (
                              <TableSortLabel
                                active={Boolean(sorted)}
                                direction={sorted || 'asc'}
                                onClick={header.column.getToggleSortingHandler()}
                              >
                                <table.FlexRender header={header} />
                              </TableSortLabel>
                            ) : (
                              <table.FlexRender header={header} />
                            )}
                            {canResize && (
                              <Box
                                component="span"
                                role="separator"
                                tabIndex={0}
                                aria-label={`Resize ${columnLabel} column`}
                                aria-orientation="vertical"
                                aria-valuemin={header.column.columnDef.minSize ?? 20}
                                aria-valuemax={header.column.columnDef.maxSize ?? 1000}
                                aria-valuenow={header.getSize()}
                                onMouseDown={(event) => {
                                  event.stopPropagation();
                                  header.getResizeHandler()(event);
                                }}
                                onTouchStart={(event) => {
                                  event.stopPropagation();
                                  header.getResizeHandler()(event);
                                }}
                                onDoubleClick={() => header.column.resetSize()}
                                onKeyDown={(event) => {
                                  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                                  event.preventDefault();
                                  event.stopPropagation();
                                  const direction = event.key === 'ArrowRight' ? 1 : -1;
                                  const minSize = header.column.columnDef.minSize ?? 20;
                                  const maxSize = header.column.columnDef.maxSize ?? 800;
                                  const nextSize = Math.max(
                                    minSize,
                                    Math.min(
                                      maxSize,
                                      header.getSize() + direction * COLUMN_RESIZE_KEYBOARD_STEP,
                                    ),
                                  );
                                  handleColumnSizingChange((current) => ({
                                    ...current,
                                    [columnId]: nextSize,
                                  }));
                                }}
                                sx={{
                                  position: 'absolute',
                                  top: 0,
                                  right: -4,
                                  width: 8,
                                  height: '100%',
                                  cursor: 'col-resize',
                                  touchAction: 'none',
                                  zIndex: 1,
                                  '&::after': {
                                    content: '""',
                                    position: 'absolute',
                                    top: '20%',
                                    bottom: '20%',
                                    left: '3px',
                                    width: '2px',
                                    bgcolor: header.column.getIsResizing() ? 'primary.main' : 'divider',
                                  },
                                  '&:focus-visible': {
                                    outline: '2px solid',
                                    outlineColor: 'primary.main',
                                    outlineOffset: '-2px',
                                  },
                                }}
                              />
                            )}
                          </TableCell>
                        );
                      })}
                    </TableRow>
                  ))}
                </TableHead>
                <DeletingDocumentIdsContext.Provider value={deletingDocumentIds}>
                  <TableBody>
                    {table.getRowModel().rows.map((row) => (
                      <TableRow
                        key={row.id}
                        data-testid="document-table-row"
                        selected={row.getIsSelected()}
                        sx={{
                          cursor: 'pointer',
                          '&:hover': { bgcolor: 'action.hover' },
                        }}
                      >
                        {row.getVisibleCells().map((cell) => {
                          const columnId = cell.column.id;
                          const isSelectionColumn = columnId === DOCUMENT_SELECTION_COLUMN_ID;
                          const isFlexiblePaperColumn = columnId === 'filename' && !hasCustomColumnSizing;
                          return (
                            <TableCell
                              key={cell.id}
                              sx={{
                                width: isFlexiblePaperColumn ? 'auto' : cell.column.getSize(),
                                maxWidth: isFlexiblePaperColumn ? undefined : cell.column.getSize(),
                                overflow: 'hidden',
                                borderBottomColor: 'divider',
                                px: isSelectionColumn ? 0.5 : 1.5,
                                py: tablePreferences.density === 'compact' ? 0.625 : 1.125,
                                textOverflow: 'ellipsis',
                                whiteSpace: columnId === 'creationDate' ? 'nowrap' : 'normal',
                              }}
                            >
                              <table.FlexRender cell={cell} />
                            </TableCell>
                          );
                        })}
                      </TableRow>
                    ))}
                  </TableBody>
                </DeletingDocumentIdsContext.Provider>
              </Table>
            </TableContainer>
            <TablePagination
              component="div"
              count={totalCount}
              page={paginationModel.page}
              rowsPerPage={paginationModel.pageSize}
              rowsPerPageOptions={DOCUMENT_PAGE_SIZE_OPTIONS}
              onPageChange={(_event, page) => {
                handlePaginationModelChange({ ...paginationModel, page });
              }}
              onRowsPerPageChange={(event) => {
                handlePaginationModelChange({ page: 0, pageSize: Number(event.target.value) });
              }}
              sx={{
                flex: '0 0 auto',
                borderTop: 1,
                borderColor: 'divider',
              }}
            />
          </Paper>
        )}
      </Box>

      <DocumentDetailsDialog
        open={detailsDialogOpen}
        documentId={selectedDocumentId}
        documentSummary={toDocumentSummary(liveSelectedDocument)}
        focusSection={detailsFocusSection}
        onClose={handleCloseDetails}
        onDelete={executeDocumentDelete}
        onReembed={onReembed ? (id) => Promise.resolve(onReembed(id)) : undefined}
        onRefreshRequested={() => Promise.resolve(onRefresh())}
        disableActions={isSelectedDocumentDeleting || isSelectedDocumentIneligible}
      />
      <DeleteDocumentDialog
        open={deleteConfirmDocument !== null}
        paperName={getPaperDisplayName(liveDeleteConfirmDocument ?? deleteConfirmDocument)}
        deleting={isDeleteConfirmDeleting}
        confirmDisabled={isDeleteConfirmIneligible}
        onCancel={handleCancelDelete}
        onConfirm={() => void handleConfirmDelete()}
      />
      <DocumentDownloadDialog
        open={downloadDialogOpen}
        documentId={downloadDocumentId}
        onClose={handleCloseDownload}
        onOpenFilesInDetails={handleOpenFilesInDetails}
      />
      {onMetadataUpdate && (
        <EditDocumentDialog
          open={editDialogOpen}
          documentId={editDocument?.id ?? ''}
          currentTitle={editDocument?.title ?? null}
          currentFilename={editDocument?.filename ?? ''}
          onClose={() => {
            setEditDialogOpen(false);
            setEditDocument(null);
          }}
          onSave={async (docId, title, filename) => {
            await onMetadataUpdate(docId, title, filename);
            onRefresh();
          }}
        />
      )}
    </Box>
  );
};

export default React.memo(DocumentList);
