import React from 'react';
import { Link as RouterLink, useLocation, useNavigate } from 'react-router-dom';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Divider,
  FormControlLabel,
  IconButton,
  LinearProgress,
  Link,
  Paper,
  Stack,
  Tab,
  Tabs,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
  alpha,
  useTheme,
} from '@mui/material';
import {
  CheckCircle as CheckCircleIcon,
  CloudUpload as CloudUploadIcon,
  ContentCopy as ContentCopyIcon,
  ErrorOutlined as ErrorOutlineIcon,
  ExpandLess as ExpandLessIcon,
  ExpandMore as ExpandMoreIcon,
  FileOpen as FileOpenIcon,
  HourglassTop as HourglassTopIcon,
  PlayArrow as PlayArrowIcon,
  Refresh as RefreshIcon,
  Search as SearchIcon,
  WarningAmber as WarningAmberIcon,
} from '@mui/icons-material';
import { tactileButtonSx } from '@/components/common/buttonStyles';
import { UNNAMED_FILE_LABEL } from '@/components/pdfViewer/viewerFiles';
import {
  applyBatchLimitToReferences,
  formatBatchLimitWarning,
  parseReferenceQueryParams,
} from '@/features/documents/referenceDeepLinks';
import {
  uploadPdfDocument,
  validatePdfSelection,
} from '@/features/documents/pdfUploadFlow';
import type {
  IdentifierSourceFile,
  IdentifierSourceListedFile,
  IdentifierSourceListing,
  ListingRefusalCode,
} from '@/features/documents/paperSourceFiles';
import {
  PDF_JOB_FALLBACK_POLL_INTERVAL_MS,
  PDF_JOB_LIMIT,
  PDF_JOB_WINDOW_DAYS,
} from '@/features/documents/documentIntakeConfig';
import { buildPdfTerminalNotification } from '@/features/documents/pdfTerminalNotifications';
import {
  autoResumePausedSupplementJobs,
  discoverPausedSupplementJobs,
  markVisibleTabReturn,
  subscribePausedSupplementResumeEvents,
} from '@/features/documents/pausedSupplementAutoResume';
import { emitGlobalToast } from '@/lib/globalNotifications';
import PdfJobsPanel from '../../components/weaviate/PdfJobsPanel';
import {
  ADDABLE_TEXT,
  ADD_LITERATURE_TEXT,
  DEFAULT_PROVIDER_LABEL,
  NOT_TICKABLE_REASON_TEXT,
  OBSERVATION_TEXT,
  TRY_AGAIN_BUTTON_TEXT,
  addFilesRefusalText,
  duplicateCopiesText,
  fewCharactersNote,
  fileNoLongerChoosableText,
  formatListedFileSize,
  importWithSupplementsButtonText,
  listingRefusalText,
  notShownText,
  resolveProviderShortLabel,
  sourceFileStatusText,
  unconvertedTickableSupplementText,
} from '../../components/weaviate/paperFileReasonText';
import { OmittedSheetsNote } from '../../components/weaviate/OmittedSheetsNote';
import {
  cancelPdfJob,
  fetchDocumentSourceFiles,
  fetchDocumentSourceProviderConfiguration,
  fetchPdfJobs,
  importSourceIdentifiers,
  resolveSourceIdentifiers,
  SourceIdentifierImportError,
  type ChosenSupplementInput,
  type DocumentSourceProviderMetadata,
  type LiteratureImportResult,
  type LiteratureImportStatus,
  type PdfProcessingJob,
} from '../../services/weaviate';

type ImportMode = 'identifiers' | 'upload';
type PendingAction = 'resolve' | 'import' | null;
type UploadStatus = 'idle' | 'uploading' | 'complete' | 'error';
type IdentifierFeedback = {
  severity: 'info' | 'success' | 'warning' | 'error';
  message: string;
};
type PaperFileListingEntry =
  | { status: 'loading' }
  | { status: 'loaded'; listing: IdentifierSourceListing }
  | { status: 'refused'; code: ListingRefusalCode; httpStatus: number }
  | { status: 'error' };

const statusTone: Record<
  LiteratureImportStatus,
  {
    label: string;
    chipColor: 'success' | 'info' | 'warning' | 'error' | 'default';
    icon: React.ReactElement;
  }
> = {
  resolved: {
    label: 'Resolved',
    chipColor: 'success',
    icon: <CheckCircleIcon fontSize="small" />,
  },
  imported: {
    label: 'Imported',
    chipColor: 'success',
    icon: <CheckCircleIcon fontSize="small" />,
  },
  duplicate: {
    label: 'Duplicate',
    chipColor: 'info',
    icon: <ContentCopyIcon fontSize="small" />,
  },
  invalid: {
    label: 'Invalid',
    chipColor: 'error',
    icon: <ErrorOutlineIcon fontSize="small" />,
  },
  access_denied: {
    label: 'Access denied',
    chipColor: 'warning',
    icon: <WarningAmberIcon fontSize="small" />,
  },
  conversion_running: {
    label: 'Conversion running',
    chipColor: 'warning',
    icon: <HourglassTopIcon fontSize="small" />,
  },
  conversion_failed: {
    label: 'Conversion failed',
    chipColor: 'error',
    icon: <ErrorOutlineIcon fontSize="small" />,
  },
  needs_selection: {
    label: 'Needs selection',
    chipColor: 'warning',
    icon: <WarningAmberIcon fontSize="small" />,
  },
  no_source_pdf: {
    label: 'No source PDF',
    chipColor: 'error',
    icon: <ErrorOutlineIcon fontSize="small" />,
  },
  no_converted_text: {
    label: 'No converted text',
    chipColor: 'warning',
    icon: <WarningAmberIcon fontSize="small" />,
  },
  provider_unavailable: {
    label: 'Provider unavailable',
    chipColor: 'error',
    icon: <ErrorOutlineIcon fontSize="small" />,
  },
};

const areJsonValuesEquivalent = (previous: unknown, next: unknown): boolean => {
  if (Object.is(previous, next)) {
    return true;
  }
  if (typeof previous !== 'object' || typeof next !== 'object' || previous === null || next === null) {
    return false;
  }
  if (Array.isArray(previous) || Array.isArray(next)) {
    if (!Array.isArray(previous) || !Array.isArray(next) || previous.length !== next.length) {
      return false;
    }
    return previous.every((entry, index) => areJsonValuesEquivalent(entry, next[index]));
  }
  const prevRecord = previous as Record<string, unknown>;
  const nextRecord = next as Record<string, unknown>;
  const prevKeys = Object.keys(prevRecord);
  const nextKeys = Object.keys(nextRecord);
  if (prevKeys.length !== nextKeys.length) {
    return false;
  }
  return prevKeys.every(
    (key) => Object.prototype.hasOwnProperty.call(nextRecord, key)
      && areJsonValuesEquivalent(prevRecord[key], nextRecord[key]),
  );
};

const areJobMetadataEquivalent = (
  previous: PdfProcessingJob['metadata'],
  next: PdfProcessingJob['metadata'],
): boolean => {
  if (previous === next) {
    return true;
  }
  if (!previous || !next) {
    return (previous ?? null) === (next ?? null);
  }
  return areJsonValuesEquivalent(previous, next);
};
const areJobsEquivalent = (previous: PdfProcessingJob[], next: PdfProcessingJob[]): boolean => {
  if (previous === next) {
    return true;
  }
  if (previous.length !== next.length) {
    return false;
  }

  for (let index = 0; index < previous.length; index += 1) {
    const prevJob = previous[index];
    const nextJob = next[index];

    if (
      prevJob.job_id !== nextJob.job_id ||
      prevJob.status !== nextJob.status ||
      prevJob.progress_percentage !== nextJob.progress_percentage ||
      prevJob.current_stage !== nextJob.current_stage ||
      prevJob.message !== nextJob.message ||
      prevJob.error_message !== nextJob.error_message ||
      prevJob.cancel_requested !== nextJob.cancel_requested ||
      prevJob.updated_at !== nextJob.updated_at ||
      prevJob.completed_at !== nextJob.completed_at ||
      !areJobMetadataEquivalent(prevJob.metadata, nextJob.metadata)
    ) {
      return false;
    }
  }

  return true;
};

const convertedSourceLabel = (result: LiteratureImportResult): string => {
  if (!result.source) {
    return '';
  }
  if (result.source.convertedArtifactId) {
    return `MD ${result.source.convertedArtifactId}`;
  }
  return result.source.provider === 'manual_upload' ? 'MD pending' : 'MD not available';
};

const libraryDocumentPath = (documentId: string): string => (
  `/weaviate/documents/${encodeURIComponent(documentId)}`
);

const formatObservedDate = (value: string): string => {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return parsed.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' });
};

const isListingAlreadyInLibrary = (listing: IdentifierSourceListing): boolean => (
  listing.existing_document_id !== null
  || listing.files.some((file) => file.recognized && file.not_tickable_reason === 'paper_already_in_library')
);

const isListingPaperNotImportable = (listing: IdentifierSourceListing): boolean => (
  (listing.main_status !== 'ready' && listing.main_status !== 'conversion_running')
  || (
    listing.files.length > 0
    && listing.files.every((file) => file.recognized && file.not_tickable_reason === 'paper_not_importable')
  )
);

const canChooseSupplementsForResult = (result: LiteratureImportResult): boolean => (
  result.status === 'resolved' || result.errorCode === 'file_not_tickable'
);

const mergeImportResults = (
  previousResults: LiteratureImportResult[],
  incomingResults: LiteratureImportResult[],
): LiteratureImportResult[] => {
  const incomingQueueByIdentifier = new Map<string, LiteratureImportResult[]>();
  for (const item of incomingResults) {
    const queue = incomingQueueByIdentifier.get(item.identifier);
    if (queue) {
      queue.push(item);
    } else {
      incomingQueueByIdentifier.set(item.identifier, [item]);
    }
  }
  const merged: LiteratureImportResult[] = [];
  const replacedIdentifiers = new Set<string>();
  for (const existing of previousResults) {
    if (existing.errorCode !== 'file_not_tickable') {
      merged.push(existing);
      continue;
    }
    const queue = incomingQueueByIdentifier.get(existing.identifier);
    if (queue && queue.length > 0) {
      merged.push(queue.shift()!);
      replacedIdentifiers.add(existing.identifier);
    } else if (!replacedIdentifiers.has(existing.identifier)) {
      merged.push(existing);
    }
  }
  for (const remaining of incomingQueueByIdentifier.values()) {
    merged.push(...remaining);
  }
  return merged;
};

const isAbortError = (error: unknown): boolean => (
  typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError'
);

const buildResolveFeedback = (nextResults: LiteratureImportResult[]): IdentifierFeedback => {
  if (nextResults.length === 0) {
    return {
      severity: 'warning',
      message: 'No identifiers were returned. Check the identifier format and try again.',
    };
  }

  const resolvedCount = nextResults.filter((result) => result.status === 'resolved').length;
  const duplicateCount = nextResults.filter((result) => result.status === 'duplicate').length;
  const otherUnresolvedCount = nextResults.length - resolvedCount - duplicateCount;
  const scopeWarningCount = nextResults.filter((result) => Boolean(result.scopeWarning)).length;

  if (duplicateCount === nextResults.length) {
    if (scopeWarningCount > 0) {
      return {
        severity: 'warning',
        message: `${duplicateCount} identifier${duplicateCount === 1 ? ' is' : 's are'} already in your library (${scopeWarningCount} outside your scope) — open ${duplicateCount === 1 ? 'it' : 'them'} or review warnings in Identifier Results.`,
      };
    }
    return {
      severity: 'info',
      message: `${duplicateCount} identifier${duplicateCount === 1 ? ' is' : 's are'} already in your library — open ${duplicateCount === 1 ? 'it' : 'them'} or review details in Identifier Results.`,
    };
  }

  if (duplicateCount > 0) {
    if (scopeWarningCount > 0) {
      return {
        severity: 'warning',
        message: `Resolved ${resolvedCount} of ${nextResults.length} identifier${nextResults.length === 1 ? '' : 's'} (${duplicateCount} already in your library). ${scopeWarningCount} result${scopeWarningCount === 1 ? ' is' : 's are'} outside your scope — review warnings in Identifier Results; no imports were started.`,
      };
    }
    return {
      severity: otherUnresolvedCount > 0 ? 'warning' : 'info',
      message: `Resolved ${resolvedCount} of ${nextResults.length} identifier${nextResults.length === 1 ? '' : 's'} (${duplicateCount} already in your library). Open existing papers or review details in Identifier Results; no imports were started.`,
    };
  }

  if (scopeWarningCount > 0) {
    return {
      severity: 'warning',
      message: `Resolved ${resolvedCount} of ${nextResults.length} identifier${nextResults.length === 1 ? '' : 's'}. ${scopeWarningCount} result${scopeWarningCount === 1 ? ' is' : 's are'} outside your scope — review warnings in Identifier Results; no imports were started.`,
    };
  }

  return {
    severity: otherUnresolvedCount === 0 ? 'success' : 'warning',
    message: `Resolved ${resolvedCount} of ${nextResults.length} identifier${nextResults.length === 1 ? '' : 's'}. Review Identifier Results; no imports were started.`,
  };
};

const buildImportFeedback = (
  mergedResults: LiteratureImportResult[],
  importedCount: number,
): IdentifierFeedback => {
  const duplicateCount = mergedResults.filter((result) => result.status === 'duplicate').length;
  const otherNonImportedCount = mergedResults.filter(
    (result) => result.status !== 'imported' && result.status !== 'duplicate',
  ).length;
  const scopeWarningCount = mergedResults.filter((result) => Boolean(result.scopeWarning)).length;

  if (importedCount > 0) {
    if (duplicateCount > 0) {
      if (scopeWarningCount > 0) {
        return {
          severity: 'warning',
          message: `Started ${importedCount} import job${importedCount === 1 ? '' : 's'}; ${duplicateCount} identifier${duplicateCount === 1 ? ' is' : 's are'} already in your library. ${scopeWarningCount} result${scopeWarningCount === 1 ? ' is' : 's are'} outside your scope — review warnings in Identifier Results; progress remains visible in PDF Jobs.`,
        };
      }
      return {
        severity: otherNonImportedCount > 0 ? 'warning' : 'success',
        message: `Started ${importedCount} import job${importedCount === 1 ? '' : 's'}; ${duplicateCount} identifier${duplicateCount === 1 ? ' is' : 's are'} already in your library. Progress remains visible in PDF Jobs, and existing papers can be opened from Identifier Results.`,
      };
    }
    if (scopeWarningCount > 0) {
      return {
        severity: 'warning',
        message: `Started ${importedCount} import job${importedCount === 1 ? '' : 's'}. ${scopeWarningCount} result${scopeWarningCount === 1 ? ' is' : 's are'} outside your scope — review warnings in Identifier Results; progress remains visible in PDF Jobs.`,
      };
    }
    return {
      severity: 'success',
      message: `Started ${importedCount} import job${importedCount === 1 ? '' : 's'}. Progress remains visible in PDF Jobs.`,
    };
  }

  if (duplicateCount > 0 && otherNonImportedCount === 0) {
    if (scopeWarningCount > 0) {
      return {
        severity: 'warning',
        message: `${duplicateCount} identifier${duplicateCount === 1 ? ' is' : 's are'} already in your library (${scopeWarningCount} outside your scope) — open ${duplicateCount === 1 ? 'it' : 'them'} or review warnings in Identifier Results.`,
      };
    }
    return {
      severity: 'info',
      message: `${duplicateCount} identifier${duplicateCount === 1 ? ' is' : 's are'} already in your library — open ${duplicateCount === 1 ? 'it' : 'them'} or review details in Identifier Results.`,
    };
  }

  if (duplicateCount > 0) {
    if (scopeWarningCount > 0) {
      return {
        severity: 'warning',
        message: `No import jobs were started (${duplicateCount} already in your library). ${scopeWarningCount} result${scopeWarningCount === 1 ? ' is' : 's are'} outside your scope — review warnings in Identifier Results.`,
      };
    }
    return {
      severity: 'warning',
      message: `No import jobs were started (${duplicateCount} already in your library). Open existing papers or review details in Identifier Results.`,
    };
  }

  if (scopeWarningCount > 0) {
    return {
      severity: 'warning',
      message: `No import jobs were started. ${scopeWarningCount} result${scopeWarningCount === 1 ? ' is' : 's are'} outside your scope — review warnings in Identifier Results for details.`,
    };
  }

  return {
    severity: 'warning',
    message: 'No import jobs were started. Review Identifier Results for details.',
  };
};

interface PaperSupplementsPanelProps {
  panelId: string;
  identifier: string;
  entry: PaperFileListingEntry | undefined;
  displayProvider: string;
  selectedByFileId: Record<string, ChosenSupplementInput> | undefined;
  disabled: boolean;
  onToggleFile: (identifier: string, file: IdentifierSourceFile) => void;
  onRetry: (identifier: string) => void;
}

const PaperSupplementsPanel: React.FC<PaperSupplementsPanelProps> = ({
  panelId,
  identifier,
  entry,
  displayProvider,
  selectedByFileId,
  disabled,
  onToggleFile,
  onRetry,
}) => {
  if (!entry || entry.status === 'loading') {
    return (
      <Stack id={panelId} direction="row" spacing={1} sx={{ alignItems: 'center', py: 0.5 }}>
        <CircularProgress size={16} />
        <Typography variant="body2">Loading this paper&apos;s files...</Typography>
      </Stack>
    );
  }

  if (entry.status === 'error') {
    return (
      <Box id={panelId}>
        <Alert
          severity="warning"
          action={(
            <Button
              color="inherit"
              size="small"
              onClick={() => onRetry(identifier)}
              disabled={disabled}
            >
              {TRY_AGAIN_BUTTON_TEXT}
            </Button>
          )}
        >
          {ADD_LITERATURE_TEXT.listingFailedImportMainOnly}
        </Alert>
      </Box>
    );
  }

  if (entry.status === 'refused') {
    const refusalText = listingRefusalText(entry.code, entry.httpStatus, displayProvider);
    if (refusalText === null) {
      return null;
    }
    return (
      <Box id={panelId}>
        <Alert
          severity="warning"
          action={(
            <Button
              color="inherit"
              size="small"
              onClick={() => onRetry(identifier)}
              disabled={disabled}
            >
              {TRY_AGAIN_BUTTON_TEXT}
            </Button>
          )}
        >
          {refusalText}
        </Alert>
      </Box>
    );
  }

  const { listing } = entry;
  if (isListingAlreadyInLibrary(listing)) {
    return null;
  }

  if (isListingPaperNotImportable(listing)) {
    return (
      <Box id={panelId}>
        <Alert severity="warning">
          {NOT_TICKABLE_REASON_TEXT.paper_not_importable(displayProvider)}
        </Alert>
      </Box>
    );
  }

  const hasNonMainFiles = listing.files.some((file) => !(file.recognized && file.file_role === 'main'));
  const hasOtherFiles = hasNonMainFiles
    || listing.not_shown_count > 0
    || listing.duplicate_copies_count > 0;

  const renderListedFileRow = (file: IdentifierSourceListedFile) => {
    const fileName = file.display_name || UNNAMED_FILE_LABEL;
    const formattedSize = formatListedFileSize(file.size_bytes);
    const isMainFile = file.recognized && file.file_role === 'main';

    if (isMainFile) {
      return (
        <Box component="li" key={file.provider_file_id} sx={{ py: 0.5, listStyle: 'none' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', columnGap: 1, rowGap: 0.25, flexWrap: 'wrap' }}>
            <FormControlLabel
              control={<Checkbox size="small" checked disabled />}
              label={(
                <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: 'anywhere' }}>
                  {fileName}
                </Typography>
              )}
              sx={{ m: 0, alignItems: 'center' }}
            />
            {formattedSize !== null ? (
              <Typography
                component="span"
                variant="caption"
                color="text.secondary"
                sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
              >
                {formattedSize}
              </Typography>
            ) : null}
          </Box>
          <Typography variant="body2" color="text.secondary" sx={{ pl: 4 }}>
            {ADD_LITERATURE_TEXT.mainPaperAlwaysImported}
          </Typography>
        </Box>
      );
    }

    const observation = file.recognized ? file.last_provider_observation : null;
    const fewCharacters = file.recognized ? file.check.few_characters_count : null;
    const omittedSheetSummary = file.recognized && file.check.status === 'passed'
      ? file.check.sheet_summary
      : null;

    if (file.recognized && file.tickable) {
      const isSelected = Boolean(selectedByFileId?.[file.provider_file_id]);
      const isUnconverted = file.status === 'no_converted_text';
      const description = isUnconverted
        ? unconvertedTickableSupplementText(displayProvider)
        : ADDABLE_TEXT(displayProvider);
      const descriptionId = isUnconverted
        ? `${panelId}-file-${file.provider_file_id}-desc`
        : undefined;

      return (
        <Box component="li" key={file.provider_file_id} sx={{ py: 0.5, listStyle: 'none' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', columnGap: 1, rowGap: 0.25, flexWrap: 'wrap' }}>
            <FormControlLabel
              control={(
                <Checkbox
                  size="small"
                  checked={isSelected}
                  disabled={disabled}
                  onChange={() => onToggleFile(identifier, file)}
                  slotProps={descriptionId ? { input: { 'aria-describedby': descriptionId } } : undefined}
                />
              )}
              label={(
                <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: 'anywhere' }}>
                  {fileName}
                </Typography>
              )}
              sx={{ m: 0, alignItems: 'center' }}
            />
            {formattedSize !== null ? (
              <Typography
                component="span"
                variant="caption"
                color="text.secondary"
                sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
              >
                {formattedSize}
              </Typography>
            ) : null}
          </Box>
          <Typography id={descriptionId} variant="body2" color="text.secondary" sx={{ pl: 4 }}>
            {description}
          </Typography>
          {fewCharacters !== null ? (
            <Typography variant="body2" color="text.secondary" sx={{ pl: 4 }}>
              {fewCharactersNote(fewCharacters)}
            </Typography>
          ) : null}
          <OmittedSheetsNote summary={omittedSheetSummary} sx={{ pl: 4 }} />
          {observation ? (
            <Typography variant="body2" color="text.secondary" sx={{ pl: 4 }}>
              {OBSERVATION_TEXT[observation.code](displayProvider, formatObservedDate(observation.observed_at))}
            </Typography>
          ) : null}
        </Box>
      );
    }

    return (
      <Box component="li" key={file.provider_file_id} sx={{ py: 0.5, pl: 4, listStyle: 'none' }}>
        <Box sx={{ display: 'flex', alignItems: 'baseline', columnGap: 1, rowGap: 0.25, flexWrap: 'wrap' }}>
          <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: 'anywhere' }}>
            {fileName}
          </Typography>
          {formattedSize !== null ? (
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
              sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
            >
              {formattedSize}
            </Typography>
          ) : null}
        </Box>
        <Typography variant="body2" color="text.secondary">
          {sourceFileStatusText(file, displayProvider)}
        </Typography>
        {fewCharacters !== null ? (
          <Typography variant="body2" color="text.secondary">
            {fewCharactersNote(fewCharacters)}
          </Typography>
        ) : null}
        <OmittedSheetsNote summary={omittedSheetSummary} />
        {observation ? (
          <Typography variant="body2" color="text.secondary">
            {OBSERVATION_TEXT[observation.code](displayProvider, formatObservedDate(observation.observed_at))}
          </Typography>
        ) : null}
      </Box>
    );
  };

  return (
    <Stack id={panelId} spacing={0.75} aria-label={`Supplements for ${identifier}`}>
      <Box component="ul" aria-label={`Files for ${identifier}`} sx={{ m: 0, p: 0 }}>
        {listing.files.map(renderListedFileRow)}
      </Box>
      {!hasOtherFiles ? (
        <Typography variant="body2" color="text.secondary" sx={{ pl: 4 }}>
          {`${displayProvider} has no other files for this paper.`}
        </Typography>
      ) : null}
      {listing.not_shown_count > 0 ? (
        <Typography variant="body2" color="text.secondary">
          {notShownText(listing.not_shown_count, displayProvider)}
        </Typography>
      ) : null}
      {listing.duplicate_copies_count > 0 ? (
        <Typography variant="body2" color="text.secondary">
          {duplicateCopiesText(listing.duplicate_copies_count)}
        </Typography>
      ) : null}
    </Stack>
  );
};

const AddLiteraturePage: React.FC = () => {
  const theme = useTheme();
  const location = useLocation();
  const navigate = useNavigate();
  const panelIdPrefix = React.useId();
  const [mode, setMode] = React.useState<ImportMode>('identifiers');
  const [identifiers, setIdentifiers] = React.useState('');
  const [results, setResults] = React.useState<LiteratureImportResult[]>([]);
  const [pendingAction, setPendingAction] = React.useState<PendingAction>(null);
  const [identifierFeedback, setIdentifierFeedback] = React.useState<IdentifierFeedback | null>(null);
  const [deepLinkLimitWarning, setDeepLinkLimitWarning] = React.useState<string | null>(null);
  const [deepLinkConfigError, setDeepLinkConfigError] = React.useState<string | null>(null);
  const [uploadStatus, setUploadStatus] = React.useState<UploadStatus>('idle');
  const [uploadMessage, setUploadMessage] = React.useState<string | null>(null);
  const [jobs, setJobs] = React.useState<PdfProcessingJob[]>([]);
  const [jobsLoading, setJobsLoading] = React.useState(false);
  const [resumeConflictMessages, setResumeConflictMessages] = React.useState<Record<string, string>>({});
  const [providerPresentation, setProviderPresentation] =
    React.useState<DocumentSourceProviderMetadata | null>(null);
  const [providerPresentationError, setProviderPresentationError] =
    React.useState<string | null>(null);
  const [importBatchLimit, setImportBatchLimit] = React.useState<number | null>(null);
  const [importEnabled, setImportEnabled] = React.useState<boolean | null>(null);
  const [providerConfigLoaded, setProviderConfigLoaded] = React.useState(false);
  const [providerConfigRetryCount, setProviderConfigRetryCount] = React.useState(0);
  const [expandedIdentifiers, setExpandedIdentifiers] = React.useState<Record<string, boolean>>({});
  const [paperListings, setPaperListings] = React.useState<Record<string, PaperFileListingEntry>>({});
  const [selectedSupplementsByIdentifier, setSelectedSupplementsByIdentifier] = React.useState<
    Record<string, Record<string, ChosenSupplementInput>>
  >({});
  const [retryIdentifiers, setRetryIdentifiers] = React.useState<string[]>([]);
  const [resultsRevision, setResultsRevision] = React.useState(0);
  const resultsColumnRef = React.useRef<HTMLDivElement | null>(null);
  const intakeGenerationRef = React.useRef(0);
  const handledDeepLinkKeyRef = React.useRef<string | null>(null);
  const manualIdentifierActionForKeyRef = React.useRef<string | null>(null);
  const deepLinkReferences = React.useMemo(
    () => parseReferenceQueryParams(location.search),
    [location.search],
  );
  const deepLinkKey = React.useMemo(
    () => (deepLinkReferences.length > 0 ? `${location.key}:${deepLinkReferences.join('\n')}` : null),
    [deepLinkReferences, location.key],
  );
  const supplementSessionRef = React.useRef(0);
  const listingAbortControllersRef = React.useRef<Map<string, AbortController>>(new Map());
  const listingRequestVersionRef = React.useRef<Record<string, number>>({});
  const jobsEventSourceRef = React.useRef<EventSource | null>(null);
  const jobsPollingRef = React.useRef<number | null>(null);
  const latestJobsRef = React.useRef<PdfProcessingJob[]>([]);
  const resumeAbortControllerRef = React.useRef<AbortController | null>(null);
  const overflowScanInFlightRef = React.useRef(false);
  const seenTerminalNotificationsRef = React.useRef<Set<string>>(new Set());
  const seededTerminalNotificationsRef = React.useRef(false);
  const isWorking = pendingAction !== null;
  const isUploading = uploadStatus === 'uploading';
  const displayProvider = providerPresentation?.displayLabel?.trim() || DEFAULT_PROVIDER_LABEL;
  const shortProvider = resolveProviderShortLabel({
    providerShortLabel: providerPresentation?.shortLabel,
    providerLabel: providerPresentation?.displayLabel,
  });
  const identifierPlaceholder = providerPresentation?.identifierExamples?.join('\n');
  const identifierHelp = providerPresentationError
    ? undefined
    : providerPresentation?.identifierHelpLabel
      ?? 'Identifier guidance is not configured for the current document source; use commas or new lines to separate values.';

  const clearSupplementState = React.useCallback(() => {
    supplementSessionRef.current += 1;
    for (const controller of listingAbortControllersRef.current.values()) {
      controller.abort();
    }
    listingAbortControllersRef.current.clear();
    listingRequestVersionRef.current = {};
    setExpandedIdentifiers({});
    setPaperListings({});
    setSelectedSupplementsByIdentifier({});
    setRetryIdentifiers([]);
  }, []);

  const retainSupplementStateForIdentifiers = React.useCallback((keep: ReadonlySet<string>) => {
    for (const [identifier, controller] of listingAbortControllersRef.current.entries()) {
      if (!keep.has(identifier)) {
        controller.abort();
        listingAbortControllersRef.current.delete(identifier);
      }
    }
    for (const identifier of Object.keys(listingRequestVersionRef.current)) {
      if (!keep.has(identifier)) {
        delete listingRequestVersionRef.current[identifier];
      }
    }
    setPaperListings((previous) => {
      const next: Record<string, PaperFileListingEntry> = {};
      for (const [identifier, entry] of Object.entries(previous)) {
        if (keep.has(identifier)) {
          next[identifier] = entry;
        }
      }
      return next;
    });
    setSelectedSupplementsByIdentifier((previous) => {
      const next: Record<string, Record<string, ChosenSupplementInput>> = {};
      for (const [identifier, byFileId] of Object.entries(previous)) {
        if (keep.has(identifier)) {
          next[identifier] = byFileId;
        }
      }
      return next;
    });
    setExpandedIdentifiers(() => {
      const next: Record<string, boolean> = {};
      for (const identifier of keep) {
        next[identifier] = true;
      }
      return next;
    });
  }, []);

  React.useEffect(() => () => {
    supplementSessionRef.current += 1;
    for (const controller of listingAbortControllersRef.current.values()) {
      controller.abort();
    }
    listingAbortControllersRef.current.clear();
  }, []);

  const loadPaperSourceFiles = React.useCallback(async (identifier: string) => {
    const supplementSession = supplementSessionRef.current;
    listingAbortControllersRef.current.get(identifier)?.abort();
    const controller = new AbortController();
    listingAbortControllersRef.current.set(identifier, controller);
    const requestVersion = (listingRequestVersionRef.current[identifier] ?? 0) + 1;
    listingRequestVersionRef.current[identifier] = requestVersion;

    setPaperListings((previous) => ({
      ...previous,
      [identifier]: { status: 'loading' },
    }));

    try {
      const result = await fetchDocumentSourceFiles(identifier, controller.signal);
      if (
        controller.signal.aborted
        || supplementSessionRef.current !== supplementSession
        || listingRequestVersionRef.current[identifier] !== requestVersion
      ) {
        return;
      }

      if (result.kind === 'refused') {
        setPaperListings((previous) => ({
          ...previous,
          [identifier]: { status: 'refused', code: result.code, httpStatus: result.httpStatus },
        }));
        if (result.code === 'document_source_import_disabled') {
          setExpandedIdentifiers((previous) => {
            if (!previous[identifier]) {
              return previous;
            }
            const next = { ...previous };
            delete next[identifier];
            return next;
          });
          setSelectedSupplementsByIdentifier((previous) => {
            if (!previous[identifier]) {
              return previous;
            }
            const next = { ...previous };
            delete next[identifier];
            return next;
          });
        }
        return;
      }

      setPaperListings((previous) => ({
        ...previous,
        [identifier]: { status: 'loaded', listing: result.listing },
      }));

      const duplicateInLibrary = isListingAlreadyInLibrary(result.listing);
      if (duplicateInLibrary || isListingPaperNotImportable(result.listing)) {
        if (duplicateInLibrary) {
          setExpandedIdentifiers((previous) => {
            if (!previous[identifier]) {
              return previous;
            }
            const next = { ...previous };
            delete next[identifier];
            return next;
          });
        }
        setSelectedSupplementsByIdentifier((previous) => {
          if (!previous[identifier]) {
            return previous;
          }
          const next = { ...previous };
          delete next[identifier];
          return next;
        });
      }
    } catch (error) {
      if (
        isAbortError(error)
        || controller.signal.aborted
        || supplementSessionRef.current !== supplementSession
        || listingRequestVersionRef.current[identifier] !== requestVersion
      ) {
        return;
      }
      setPaperListings((previous) => ({
        ...previous,
        [identifier]: { status: 'error' },
      }));
    } finally {
      if (listingAbortControllersRef.current.get(identifier) === controller) {
        listingAbortControllersRef.current.delete(identifier);
      }
    }
  }, []);

  const handleToggleChooseSupplements = React.useCallback(
    (identifier: string) => {
      const nextExpanded = !expandedIdentifiers[identifier];
      setExpandedIdentifiers((previous) => ({
        ...previous,
        [identifier]: nextExpanded,
      }));
      if (nextExpanded && !paperListings[identifier]) {
        void loadPaperSourceFiles(identifier);
      }
    },
    [expandedIdentifiers, loadPaperSourceFiles, paperListings],
  );

  const handleToggleSupplementSelection = React.useCallback(
    (identifier: string, file: IdentifierSourceFile) => {
      if (!file.tickable || file.file_role === 'main') {
        return;
      }
      setSelectedSupplementsByIdentifier((previous) => {
        const existingForIdentifier = previous[identifier] ?? {};
        if (existingForIdentifier[file.provider_file_id]) {
          const nextForIdentifier = { ...existingForIdentifier };
          delete nextForIdentifier[file.provider_file_id];
          const next = { ...previous };
          if (Object.keys(nextForIdentifier).length === 0) {
            delete next[identifier];
          } else {
            next[identifier] = nextForIdentifier;
          }
          return next;
        }
        return {
          ...previous,
          [identifier]: {
            ...existingForIdentifier,
            [file.provider_file_id]: {
              identifier,
              provider_file_id: file.provider_file_id,
              md5: file.md5,
              converted_md5: file.converted_md5,
            },
          },
        };
      });
    },
    [],
  );

  const selectedSupplements = React.useMemo<ChosenSupplementInput[]>(() => {
    const selectableIdentifiers = new Set(
      results
        .filter(canChooseSupplementsForResult)
        .map((result) => result.identifier),
    );
    const chosen: ChosenSupplementInput[] = [];
    for (const [identifier, byFileId] of Object.entries(selectedSupplementsByIdentifier)) {
      if (!selectableIdentifiers.has(identifier)) {
        continue;
      }
      const listingEntry = paperListings[identifier];
      if (
        listingEntry?.status === 'refused'
        && listingEntry.code === 'document_source_import_disabled'
      ) {
        continue;
      }
      if (
        listingEntry?.status === 'loaded'
        && (isListingAlreadyInLibrary(listingEntry.listing) || isListingPaperNotImportable(listingEntry.listing))
      ) {
        continue;
      }
      chosen.push(...Object.values(byFileId));
    }
    return chosen;
  }, [paperListings, results, selectedSupplementsByIdentifier]);

  const selectedSupplementCount = selectedSupplements.length;

  const handleRetryProviderConfig = React.useCallback(() => {
    setDeepLinkConfigError(null);
    setProviderConfigLoaded(false);
    setProviderConfigRetryCount((previous) => previous + 1);
  }, []);

  React.useEffect(() => {
    let active = true;
    void fetchDocumentSourceProviderConfiguration()
      .then((configuration) => {
        if (active) {
          setProviderPresentationError(null);
          setProviderPresentation(
            configuration.importEnabled ? configuration.presentation : null,
          );
          setImportBatchLimit(configuration.importBatchLimit ?? null);
          setImportEnabled(configuration.importEnabled);
          setProviderConfigLoaded(true);
        }
      })
      .catch((error) => {
        console.error('Failed to load document-source presentation:', error);
        if (active) {
          setProviderPresentation(null);
          setImportBatchLimit(null);
          setImportEnabled(null);
          setProviderPresentationError(
            'Identifier guidance could not be loaded. Try refreshing the page.',
          );
          setProviderConfigLoaded(true);
        }
      });
    return () => {
      active = false;
    };
  }, [providerConfigRetryCount]);

  const notifyTerminalJobTransitions = React.useCallback((nextJobs: PdfProcessingJob[]) => {
    const seedOnly = !seededTerminalNotificationsRef.current;

    for (const job of nextJobs) {
      const notification = buildPdfTerminalNotification(job);
      if (!notification) {
        continue;
      }

      const key = notification.key;
      if (seenTerminalNotificationsRef.current.has(key)) {
        continue;
      }
      seenTerminalNotificationsRef.current.add(key);
      if (seedOnly) {
        continue;
      }

      emitGlobalToast({ message: notification.message, severity: notification.severity });
    }

    if (!seededTerminalNotificationsRef.current) {
      seededTerminalNotificationsRef.current = true;
    }
  }, []);

  const applyJobsUpdate = React.useCallback(
    (nextJobs: PdfProcessingJob[]) => {
      latestJobsRef.current = nextJobs;
      setJobs((previousJobs) => (areJobsEquivalent(previousJobs, nextJobs) ? previousJobs : nextJobs));
      setResumeConflictMessages((previous) => {
        if (Object.keys(previous).length === 0) {
          return previous;
        }
        const pausedIds = new Set(
          nextJobs.filter((job) => job.status === 'paused').map((job) => job.job_id),
        );
        let changed = false;
        const next: Record<string, string> = {};
        for (const [jobId, msg] of Object.entries(previous)) {
          if (pausedIds.has(jobId)) {
            next[jobId] = msg;
          } else {
            changed = true;
          }
        }
        return changed ? next : previous;
      });
      notifyTerminalJobTransitions(nextJobs);
    },
    [notifyTerminalJobTransitions],
  );

  const replaceSingleJob = React.useCallback(
    (updatedJob: PdfProcessingJob) => {
      if (updatedJob.status !== 'paused') {
        setResumeConflictMessages((previous) => {
          if (!Object.prototype.hasOwnProperty.call(previous, updatedJob.job_id)) {
            return previous;
          }
          const next = { ...previous };
          delete next[updatedJob.job_id];
          return next;
        });
      }
      setJobs((previousJobs) => {
        const index = previousJobs.findIndex((candidate) => candidate.job_id === updatedJob.job_id);
        if (index === -1) {
          return previousJobs;
        }
        const nextJobs = previousJobs.slice();
        nextJobs[index] = updatedJob;
        latestJobsRef.current = nextJobs;
        return areJobsEquivalent(previousJobs, nextJobs) ? previousJobs : nextJobs;
      });
      notifyTerminalJobTransitions([updatedJob]);
    },
    [notifyTerminalJobTransitions],
  );

  const runOverflowPausedDiscovery = React.useCallback((ownerSignal: AbortSignal | undefined) => {
    if (
      !ownerSignal
      || ownerSignal.aborted
      || document.visibilityState === 'hidden'
      || overflowScanInFlightRef.current
    ) {
      return;
    }
    overflowScanInFlightRef.current = true;
    void discoverPausedSupplementJobs({ signal: ownerSignal })
      .then((allPaused) => {
        if (ownerSignal.aborted || document.visibilityState === 'hidden' || allPaused.length === 0) {
          return;
        }
        autoResumePausedSupplementJobs(allPaused, { signal: ownerSignal });
      })
      .catch(() => {
        // Best-effort overflow paused-job discovery.
      })
      .finally(() => {
        overflowScanInFlightRef.current = false;
      });
  }, []);

  const refreshJobs = React.useCallback(async (silent = false) => {
    const ownerSignal = resumeAbortControllerRef.current?.signal;
    if (!silent) {
      setJobsLoading(true);
    }

    try {
      const payload = await fetchPdfJobs({
        windowDays: PDF_JOB_WINDOW_DAYS,
        limit: PDF_JOB_LIMIT,
        offset: 0,
      });
      if (ownerSignal?.aborted) {
        return;
      }
      applyJobsUpdate(payload.jobs);
      const hasMoreHistoryPages =
        (typeof payload.total === 'number' && payload.total > payload.jobs.length)
        || payload.jobs.length >= PDF_JOB_LIMIT;
      if (hasMoreHistoryPages && document.visibilityState !== 'hidden') {
        runOverflowPausedDiscovery(ownerSignal ?? resumeAbortControllerRef.current?.signal);
      }
    } catch (error) {
      console.error('Error fetching PDF jobs:', error);
    } finally {
      if (!silent && !ownerSignal?.aborted) {
        setJobsLoading(false);
      }
    }
  }, [applyJobsUpdate, runOverflowPausedDiscovery]);

  const triggerPausedAutoResume = React.useCallback(
    (candidateJobs: PdfProcessingJob[]) => {
      const ownerSignal = resumeAbortControllerRef.current?.signal;
      if (ownerSignal?.aborted) {
        return;
      }
      autoResumePausedSupplementJobs(candidateJobs, {
        signal: ownerSignal,
      });
    },
    [],
  );

  React.useEffect(() => {
    const controller = new AbortController();
    resumeAbortControllerRef.current = controller;
    const unsubscribe = subscribePausedSupplementResumeEvents((event) => {
      if (event.type === 'resumed') {
        replaceSingleJob(event.job);
      } else {
        if (event.message.trim()) {
          setResumeConflictMessages((previous) => ({
            ...previous,
            [event.jobId]: event.message.trim(),
          }));
        }
        void refreshJobs(true);
      }
    });
    const handleReturnToVisibleTab = () => {
      if (document.visibilityState === 'hidden') {
        return;
      }
      markVisibleTabReturn();
      if (latestJobsRef.current.length > 0) {
        triggerPausedAutoResume(latestJobsRef.current);
      }
      runOverflowPausedDiscovery(controller.signal);
    };
    document.addEventListener('visibilitychange', handleReturnToVisibleTab);
    window.addEventListener('focus', handleReturnToVisibleTab);
    return () => {
      controller.abort();
      if (resumeAbortControllerRef.current === controller) {
        resumeAbortControllerRef.current = null;
      }
      unsubscribe();
      document.removeEventListener('visibilitychange', handleReturnToVisibleTab);
      window.removeEventListener('focus', handleReturnToVisibleTab);
    };
  }, [refreshJobs, replaceSingleJob, runOverflowPausedDiscovery, triggerPausedAutoResume]);

  React.useEffect(() => {
    if (jobs.length > 0) {
      triggerPausedAutoResume(jobs);
    }
  }, [jobs, triggerPausedAutoResume]);

  React.useEffect(() => {
    const startJobsPolling = () => {
      if (jobsPollingRef.current !== null) {
        return;
      }
      jobsPollingRef.current = window.setInterval(() => {
        void refreshJobs(true);
      }, PDF_JOB_FALLBACK_POLL_INTERVAL_MS);
    };

    void refreshJobs();

    try {
      const streamQuery = new URLSearchParams({
        window_days: String(PDF_JOB_WINDOW_DAYS),
        limit: String(PDF_JOB_LIMIT),
      });
      const source = new EventSource(`/api/weaviate/pdf-jobs/stream?${streamQuery.toString()}`);
      jobsEventSourceRef.current = source;

      source.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data) as { jobs?: PdfProcessingJob[]; final?: boolean };
          if (payload.final) {
            return;
          }
          if (Array.isArray(payload.jobs)) {
            applyJobsUpdate(payload.jobs);
          }
        } catch (parseError) {
          console.error('Failed to parse PDF jobs stream payload:', parseError);
        }
      };

      source.onerror = () => {
        source.close();
        jobsEventSourceRef.current = null;
        startJobsPolling();
      };
    } catch (error) {
      console.error('Failed to open PDF jobs stream:', error);
      startJobsPolling();
    }

    return () => {
      if (jobsEventSourceRef.current) {
        jobsEventSourceRef.current.close();
        jobsEventSourceRef.current = null;
      }
      if (jobsPollingRef.current !== null) {
        window.clearInterval(jobsPollingRef.current);
        jobsPollingRef.current = null;
      }
    };
  }, [applyJobsUpdate, refreshJobs]);

  const handleCancelJob = React.useCallback(async (jobId: string) => {
    try {
      const response = await cancelPdfJob(jobId);
      if (response.job) {
        replaceSingleJob(response.job);
      }
      emitGlobalToast({ message: response.message, severity: 'info' });
      await refreshJobs(true);
    } catch (error) {
      console.error('Failed to cancel PDF job:', error);
      emitGlobalToast({
        message: error instanceof Error ? error.message : 'Failed to cancel job',
        severity: 'error',
      });
    }
  }, [refreshJobs, replaceSingleJob]);

  const handleOpenPaperFiles = React.useCallback(
    (documentId: string) => {
      navigate(`${libraryDocumentPath(documentId)}?section=files`);
    },
    [navigate],
  );

  const notifyResultsUpdated = React.useCallback(() => {
    setResultsRevision((previous) => previous + 1);
    const hasMatchMedia = typeof window !== 'undefined' && typeof window.matchMedia === 'function';
    const isStackedViewport = hasMatchMedia
      && window.matchMedia(`(max-width: ${theme.breakpoints.values.lg - 1}px)`).matches;
    if (isStackedViewport) {
      const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      resultsColumnRef.current?.scrollIntoView?.({
        behavior: prefersReducedMotion ? 'auto' : 'smooth',
        block: 'nearest',
      });
    }
  }, [theme.breakpoints.values.lg]);

  const runResolve = React.useCallback((rawIdentifiers: string) => {
    const requestVersion = intakeGenerationRef.current + 1;
    intakeGenerationRef.current = requestVersion;
    clearSupplementState();
    setPendingAction('resolve');
    setIdentifierFeedback({ severity: 'info', message: 'Resolving identifiers…' });
    resolveSourceIdentifiers(rawIdentifiers)
      .then((payload) => {
        if (intakeGenerationRef.current !== requestVersion) {
          return;
        }
        const nextResults = payload.results;
        setResults(nextResults);
        notifyResultsUpdated();
        setIdentifierFeedback(buildResolveFeedback(nextResults));
      })
      .catch((error) => {
        if (intakeGenerationRef.current !== requestVersion) {
          return;
        }
        const message = error instanceof Error ? error.message : 'Failed to resolve source identifiers.';
        setResults([{
          identifier: rawIdentifiers,
          normalizedIdentifier: null,
          status: 'provider_unavailable',
          message,
        }]);
        notifyResultsUpdated();
        setIdentifierFeedback({ severity: 'error', message });
      })
      .finally(() => {
        if (intakeGenerationRef.current !== requestVersion) {
          return;
        }
        setPendingAction(null);
      });
  }, [clearSupplementState, notifyResultsUpdated]);

  const handleResolve = React.useCallback(() => {
    if (deepLinkKey) {
      manualIdentifierActionForKeyRef.current = deepLinkKey;
    }
    setDeepLinkConfigError(null);
    runResolve(identifiers);
  }, [deepLinkKey, identifiers, runResolve]);

  React.useEffect(() => {
    if (!deepLinkKey || deepLinkReferences.length === 0) {
      setDeepLinkConfigError(null);
      return;
    }

    if (!providerConfigLoaded) {
      return;
    }

    if (handledDeepLinkKeyRef.current === deepLinkKey) {
      return;
    }

    if (manualIdentifierActionForKeyRef.current === deepLinkKey) {
      handledDeepLinkKeyRef.current = deepLinkKey;
      setDeepLinkConfigError(null);
      return;
    }

    const hasValidBatchLimit = typeof importBatchLimit === 'number' && importBatchLimit > 0;
    if (providerPresentationError !== null || (importEnabled === true && !hasValidBatchLimit)) {
      setDeepLinkConfigError(
        'Could not load document-source settings to resolve the linked references. Try again.',
      );
      return;
    }

    setDeepLinkConfigError(null);
    handledDeepLinkKeyRef.current = deepLinkKey;

    const { included, omitted, exceeded } = applyBatchLimitToReferences(
      deepLinkReferences,
      importBatchLimit,
    );
    const prefilledIdentifiers = included.join('\n');

    setMode('identifiers');
    setIdentifiers(prefilledIdentifiers);
    setDeepLinkLimitWarning(
      exceeded && hasValidBatchLimit
        ? formatBatchLimitWarning(deepLinkReferences.length, importBatchLimit, omitted)
        : null,
    );

    if (importEnabled === false) {
      clearSupplementState();
      setResults([]);
      setPendingAction(null);
      setIdentifierFeedback({
        severity: 'warning',
        message: 'Document-source import is currently disabled.',
      });
      return;
    }

    runResolve(prefilledIdentifiers);
  }, [
    clearSupplementState,
    deepLinkKey,
    deepLinkReferences,
    importBatchLimit,
    importEnabled,
    providerConfigLoaded,
    providerPresentationError,
    runResolve,
  ]);

  const handleResolveAndImport = React.useCallback(() => {
    if (deepLinkKey) {
      manualIdentifierActionForKeyRef.current = deepLinkKey;
    }
    setDeepLinkConfigError(null);
    const requestVersion = intakeGenerationRef.current + 1;
    intakeGenerationRef.current = requestVersion;
    const isRecoveryImport = retryIdentifiers.length > 0;
    const requestIdentifiers = isRecoveryImport ? retryIdentifiers.join('\n') : identifiers;
    const retryIdentifierSet = isRecoveryImport ? new Set(retryIdentifiers) : null;
    const requestSupplements = retryIdentifierSet
      ? selectedSupplements.filter((choice) => retryIdentifierSet.has(choice.identifier))
      : selectedSupplements;
    setPendingAction('import');
    setIdentifierFeedback({ severity: 'info', message: 'Resolving identifiers and starting import jobs…' });
    importSourceIdentifiers(requestIdentifiers, requestSupplements)
      .then((payload) => {
        if (intakeGenerationRef.current !== requestVersion) {
          return;
        }
        const mergedResults = isRecoveryImport
          ? mergeImportResults(results, payload.results)
          : payload.results;
        const importedCount = payload.importedCount;
        const refusedTickableIdentifiers = Array.from(
          new Set(
            mergedResults
              .filter((result) => result.errorCode === 'file_not_tickable')
              .map((result) => result.identifier),
          ),
        );
        if (refusedTickableIdentifiers.length === 0) {
          clearSupplementState();
        } else {
          retainSupplementStateForIdentifiers(new Set(refusedTickableIdentifiers));
          setRetryIdentifiers(refusedTickableIdentifiers);
        }
        setResults(mergedResults);
        notifyResultsUpdated();
        setIdentifierFeedback(buildImportFeedback(mergedResults, importedCount));
        if (importedCount > 0) {
          void refreshJobs(true);
        }
      })
      .catch((error) => {
        if (intakeGenerationRef.current !== requestVersion) {
          return;
        }
        if (error instanceof SourceIdentifierImportError && error.code) {
          if (error.code === 'document_source_import_disabled') {
            setIdentifierFeedback({
              severity: 'error',
              message: error.message || 'Document-source import is disabled.',
            });
            return;
          }
          const refusalMessage = addFilesRefusalText(error.code, {
            provider: displayProvider,
            providerShortLabel: shortProvider,
            httpStatus: error.status,
            limitValue: error.limitValue,
          });
          setIdentifierFeedback({
            severity: 'error',
            message: refusalMessage ?? error.message,
          });
          return;
        }
        const message = error instanceof Error ? error.message : 'Failed to import source identifiers.';
        if (isRecoveryImport) {
          setIdentifierFeedback({ severity: 'error', message });
          return;
        }
        clearSupplementState();
        setResults([{
          identifier: identifiers,
          normalizedIdentifier: null,
          status: 'provider_unavailable',
          message,
        }]);
        notifyResultsUpdated();
        setIdentifierFeedback({ severity: 'error', message });
      })
      .finally(() => {
        if (intakeGenerationRef.current !== requestVersion) {
          return;
        }
        setPendingAction(null);
      });
  }, [
    clearSupplementState,
    deepLinkKey,
    displayProvider,
    identifiers,
    notifyResultsUpdated,
    refreshJobs,
    results,
    retainSupplementStateForIdentifiers,
    retryIdentifiers,
    selectedSupplements,
    shortProvider,
  ]);

  const handleReset = React.useCallback(() => {
    if (deepLinkKey) {
      manualIdentifierActionForKeyRef.current = deepLinkKey;
    }
    setIdentifiers('');
    setResults([]);
    clearSupplementState();
    setPendingAction(null);
    setIdentifierFeedback(null);
    setDeepLinkLimitWarning(null);
    setDeepLinkConfigError(null);
    intakeGenerationRef.current += 1;
    setUploadStatus('idle');
    setUploadMessage(null);
  }, [clearSupplementState, deepLinkKey]);

  const handleModeChange = React.useCallback((_event: React.SyntheticEvent, nextMode: ImportMode) => {
    if (deepLinkKey) {
      manualIdentifierActionForKeyRef.current = deepLinkKey;
    }
    setMode(nextMode);
    intakeGenerationRef.current += 1;
    clearSupplementState();
    setPendingAction(null);
    setIdentifierFeedback(null);
    setDeepLinkLimitWarning(null);
    setDeepLinkConfigError(null);
    setResults([]);
    setUploadStatus('idle');
    setUploadMessage(null);
  }, [clearSupplementState, deepLinkKey]);

  const handleViewDocument = React.useCallback(
    (documentId: string | undefined, isDuplicate: boolean) => {
      if (!documentId) {
        return;
      }
      if (isDuplicate) {
        navigate(libraryDocumentPath(documentId));
        return;
      }
      navigate('/weaviate/documents');
    },
    [navigate],
  );

  const handleIdentifierChange = React.useCallback(
    (event: React.ChangeEvent<HTMLInputElement>) => {
      if (deepLinkKey) {
        manualIdentifierActionForKeyRef.current = deepLinkKey;
      }
      setIdentifiers(event.target.value);
      setResults([]);
      clearSupplementState();
      setIdentifierFeedback(null);
      setDeepLinkLimitWarning(null);
      setDeepLinkConfigError(null);
      intakeGenerationRef.current += 1;
      setPendingAction(null);
    },
    [clearSupplementState, deepLinkKey],
  );

  const handlePdfFiles = React.useCallback(async (selectedFiles: File[]) => {
    const validation = validatePdfSelection(selectedFiles, { allowMultiple: true });

    if (!validation.ok) {
      setUploadStatus('error');
      setUploadMessage(validation.error ?? 'Please select PDF files only.');
      return;
    }

    const intakeGeneration = intakeGenerationRef.current + 1;
    intakeGenerationRef.current = intakeGeneration;
    setPendingAction(null);
    setUploadStatus('uploading');
    setUploadMessage(`Uploading ${validation.files.length} PDF${validation.files.length === 1 ? '' : 's'}...`);

    let succeeded = 0;
    const failures: string[] = [];
    const uploadResults: LiteratureImportResult[] = [];

    for (const file of validation.files) {
      try {
        const documentId = await uploadPdfDocument(file);
        succeeded += 1;
        uploadResults.push({
          identifier: file.name,
          normalizedIdentifier: null,
          status: 'imported',
          message: 'Queued for background processing',
          documentId,
          filename: file.name,
          source: {
            provider: 'manual_upload',
            viewerMode: 'local_pdf',
            pdfArtifactId: 'uploaded PDF',
            sourceMd5: 'pending',
          },
        });
      } catch (error) {
        const message = error instanceof Error ? error.message : 'Upload failed';
        failures.push(`${file.name}: ${message}`);
        uploadResults.push({
          identifier: file.name,
          normalizedIdentifier: null,
          status: 'invalid',
          message,
        });
      }
    }

    if (succeeded > 0) {
      emitGlobalToast({
        message: 'Your PDFs are processing in the background. You can safely navigate away.',
        severity: 'info',
        autoHideDurationMs: 6000,
        anchorOrigin: { vertical: 'bottom', horizontal: 'left' },
      });
      void refreshJobs(true);
    }

    if (intakeGenerationRef.current !== intakeGeneration) {
      return;
    }

    setResults(uploadResults);
    notifyResultsUpdated();

    if (failures.length > 0) {
      setUploadStatus(succeeded > 0 ? 'complete' : 'error');
      setUploadMessage(`Queued ${succeeded}/${validation.files.length} PDFs. ${failures.slice(0, 2).join(' | ')}`);
      return;
    }

    setUploadStatus('complete');
    setUploadMessage(`Queued ${succeeded} PDF${succeeded === 1 ? '' : 's'} for background processing.`);
  }, [notifyResultsUpdated, refreshJobs]);

  const handleFileSelect = React.useCallback(
    async (event: React.ChangeEvent<HTMLInputElement>) => {
      await handlePdfFiles(Array.from(event.target.files ?? []));
      event.target.value = '';
    },
    [handlePdfFiles],
  );

  const handleUploadDrop = React.useCallback(
    async (event: React.DragEvent<HTMLDivElement>) => {
      event.preventDefault();
      await handlePdfFiles(Array.from(event.dataTransfer.files ?? []));
    },
    [handlePdfFiles],
  );

  return (
    <Box
      data-testid="add-literature-workspace"
      sx={{
        flex: '1 1 auto',
        minHeight: 0,
        overflow: 'auto',
        pr: { xs: 0, md: 0.5 },
      }}
    >
      <Box
        data-testid="add-literature-columns"
        sx={{
          display: 'grid',
          gridTemplateColumns: {
            xs: '1fr',
            lg: 'minmax(360px, 5fr) minmax(0, 7fr)',
          },
          gap: 2,
          alignItems: 'start',
          pb: 3,
        }}
      >
        {/* Left Column: Intake Controls with Mode Tabs Prominent at Top */}
        <Paper
          variant="outlined"
          data-testid="add-literature-input-column"
          sx={{
            borderRadius: '8px',
            overflow: 'hidden',
          }}
        >
          <Box
            sx={{
              borderBottom: 1,
              borderColor: 'divider',
              px: 1.5,
              bgcolor: 'background.paper',
            }}
          >
            <Tabs
              value={mode}
              onChange={handleModeChange}
              aria-label="Literature import mode"
              sx={{
                minHeight: 40,
                '& .MuiTab-root': {
                  minHeight: 40,
                  py: 0.75,
                  px: 1.5,
                  fontSize: '0.8125rem',
                },
              }}
            >
              <Tab
                value="identifiers"
                icon={<SearchIcon sx={{ fontSize: 18 }} />}
                iconPosition="start"
                label="By Identifiers"
              />
              <Tab
                value="upload"
                icon={<CloudUploadIcon sx={{ fontSize: 18 }} />}
                iconPosition="start"
                label="Upload PDFs"
              />
            </Tabs>
          </Box>

          <Box sx={{ p: 2 }}>
            {mode === 'identifiers' ? (
              <Stack spacing={1.5}>
                {providerPresentationError && (
                  <Alert severity="error">{providerPresentationError}</Alert>
                )}
                {deepLinkConfigError && (
                  <Alert
                    severity="warning"
                    sx={{ borderRadius: '6px' }}
                    action={(
                      <Button color="inherit" size="small" onClick={handleRetryProviderConfig}>
                        {TRY_AGAIN_BUTTON_TEXT}
                      </Button>
                    )}
                  >
                    {deepLinkConfigError}
                  </Alert>
                )}
                {deepLinkLimitWarning && (
                  <Alert severity="warning" role="alert" sx={{ borderRadius: '6px' }}>
                    {deepLinkLimitWarning}
                  </Alert>
                )}
                <TextField
                  label="Source identifiers"
                  value={identifiers}
                  onChange={handleIdentifierChange}
                  multiline
                  minRows={6}
                  fullWidth
                  placeholder={identifierPlaceholder}
                  helperText={identifierHelp}
                  slotProps={{
                    input: {
                      sx: {
                        alignItems: 'flex-start',
                        fontFamily: theme.typography.monoFontFamily,
                        fontSize: '0.875rem',
                      },
                    },
                  }}
                />
                <Stack
                  direction="row"
                  spacing={1}
                  useFlexGap
                  sx={{
                    alignItems: 'center',
                    flexWrap: 'wrap',
                  }}
                >
                  <Button
                    size="small"
                    variant="outlined"
                    startIcon={<SearchIcon sx={{ fontSize: 16 }} />}
                    onClick={handleResolve}
                    disabled={isWorking || !identifiers.trim()}
                    sx={tactileButtonSx}
                  >
                    Resolve
                  </Button>
                  <Button
                    size="small"
                    variant="contained"
                    startIcon={<PlayArrowIcon sx={{ fontSize: 18 }} />}
                    onClick={handleResolveAndImport}
                    disabled={isWorking || !identifiers.trim()}
                  >
                    {selectedSupplementCount > 0
                      ? importWithSupplementsButtonText(selectedSupplementCount)
                      : 'Resolve and Import'}
                  </Button>
                  <Button
                    size="small"
                    variant="outlined"
                    startIcon={<RefreshIcon sx={{ fontSize: 16 }} />}
                    onClick={handleReset}
                    disabled={isWorking}
                    sx={tactileButtonSx}
                  >
                    Reset
                  </Button>
                </Stack>
                <Typography variant="caption" sx={{ color: 'text.secondary', fontSize: '0.75rem' }}>
                  Resolve checks availability as a dry run. Resolve and Import starts background jobs shown in PDF Jobs.
                </Typography>
                {identifierFeedback && (
                  <Alert
                    severity={identifierFeedback.severity}
                    role="status"
                    aria-live="polite"
                    icon={isWorking ? false : undefined}
                    sx={{ borderRadius: '6px' }}
                  >
                    <Stack spacing={0.75}>
                      <Typography variant="body2">{identifierFeedback.message}</Typography>
                      {isWorking && <LinearProgress aria-label="Identifier request progress" />}
                    </Stack>
                  </Alert>
                )}
              </Stack>
            ) : (
              <Stack spacing={1.5}>
                <Paper
                  variant="outlined"
                  onDragOver={(event) => event.preventDefault()}
                  onDrop={handleUploadDrop}
                  sx={{
                    p: { xs: 2.5, md: 3 },
                    borderRadius: '8px',
                    borderStyle: 'dashed',
                    borderColor: alpha(theme.palette.primary.main, 0.45),
                    bgcolor: alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.06 : 0.04),
                    textAlign: 'center',
                  }}
                >
                  <Stack spacing={1.25} sx={{ alignItems: 'center' }}>
                    <CloudUploadIcon color="primary" sx={{ fontSize: 28 }} />
                    <Typography variant="body2" sx={{ fontWeight: 600 }}>
                      Drop PDFs here or choose files
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={{
                        color: 'text.secondary',
                        maxWidth: 420,
                        fontSize: '0.75rem',
                      }}
                    >
                      Processing continues in the background, with progress visible in PDF Jobs and final documents available in the Library.
                    </Typography>
                    <Button
                      size="small"
                      variant="contained"
                      component="label"
                      startIcon={<CloudUploadIcon sx={{ fontSize: 18 }} />}
                      disabled={isUploading}
                    >
                      Choose PDFs
                      <input hidden multiple type="file" accept="application/pdf" onChange={handleFileSelect} />
                    </Button>
                  </Stack>
                </Paper>
                {uploadMessage && (
                  <Alert
                    severity={uploadStatus === 'error' ? 'error' : uploadStatus === 'complete' ? 'success' : 'info'}
                    sx={{ borderRadius: '6px' }}
                  >
                    {uploadMessage}
                  </Alert>
                )}
              </Stack>
            )}
          </Box>
        </Paper>

        {/* Right Column: Live Resolution / Import Results & Background PDF Jobs */}
        <Stack
          ref={resultsColumnRef}
          spacing={2}
          data-testid="add-literature-results-column"
          data-results-revision={resultsRevision}
          sx={{ minWidth: 0 }}
        >
          <Paper
            variant="outlined"
            sx={{
              borderRadius: '8px',
              overflow: 'hidden',
              '@keyframes resultsAttentionPulseA': {
                '0%': {
                  borderColor: theme.palette.primary.main,
                  boxShadow: `0 0 0 3px ${alpha(theme.palette.primary.main, 0.24)}`,
                },
                '100%': {
                  borderColor: theme.palette.divider,
                  boxShadow: 'none',
                },
              },
              '@keyframes resultsAttentionPulseB': {
                '0%': {
                  borderColor: theme.palette.primary.main,
                  boxShadow: `0 0 0 3px ${alpha(theme.palette.primary.main, 0.24)}`,
                },
                '100%': {
                  borderColor: theme.palette.divider,
                  boxShadow: 'none',
                },
              },
              animation: resultsRevision > 0
                ? `${resultsRevision % 2 === 0 ? 'resultsAttentionPulseA' : 'resultsAttentionPulseB'} 1.2s ease-out`
                : 'none',
              '@media (prefers-reduced-motion: reduce)': {
                animation: 'none',
              },
            }}
          >
            <Box
              sx={{
                minHeight: 44,
                px: 2,
                py: 1,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 1.5,
              }}
            >
              <Typography
                variant="subtitle1"
                component="h2"
                sx={{ fontWeight: 600, fontSize: '0.9375rem' }}
              >
                {mode === 'identifiers' ? 'Identifier Results' : 'Upload Results'}
              </Typography>
              <Typography variant="caption" sx={{ color: 'text.secondary', fontSize: '0.75rem' }}>
                {results.length} result{results.length === 1 ? '' : 's'}
              </Typography>
            </Box>
            <Divider />

            <TableContainer sx={{ maxHeight: { xs: 440, lg: 520 } }}>
              <Table stickyHeader size="small" aria-label="Literature import results">
                <TableHead>
                  <TableRow>
                    <TableCell>Identifier</TableCell>
                    <TableCell>Status</TableCell>
                    <TableCell>Document</TableCell>
                    <TableCell>Source</TableCell>
                    <TableCell align="right">Action</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {results.length === 0 ? (
                    <TableRow>
                      <TableCell colSpan={5} sx={{ py: 3 }}>
                        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                          No import results yet.
                        </Typography>
                      </TableCell>
                    </TableRow>
                  ) : results.map((result, rowIndex) => {
                    const rowKey = `${rowIndex}-${result.identifier}-${result.status}-${result.documentId ?? result.jobId ?? result.message}`;
                    const panelId = `${panelIdPrefix}-supplements-${rowIndex}`;
                    const listingEntry = paperListings[result.identifier];
                    const listingDuplicate = listingEntry?.status === 'loaded'
                      && isListingAlreadyInLibrary(listingEntry.listing);
                    const listingImportDisabled = listingEntry?.status === 'refused'
                      && listingRefusalText(listingEntry.code, listingEntry.httpStatus, displayProvider) === null;
                    const isDuplicateRow = result.status === 'duplicate' || listingDuplicate;
                    const effectiveDocumentId = result.documentId
                      ?? (listingDuplicate ? (listingEntry.listing.existing_document_id ?? undefined) : undefined);
                    const canOpen = Boolean(effectiveDocumentId) && result.status !== 'conversion_running';
                    const tone = isDuplicateRow ? statusTone.duplicate : statusTone[result.status];
                    const canChooseSupplements = canChooseSupplementsForResult(result)
                      && !listingDuplicate
                      && !listingImportDisabled;
                    const isExpanded = canChooseSupplements && Boolean(expandedIdentifiers[result.identifier]);
                    const selectedForPaper = selectedSupplementsByIdentifier[result.identifier];
                    const selectedForPaperCount = selectedForPaper ? Object.keys(selectedForPaper).length : 0;
                    const statusMessage = result.errorCode === 'file_not_tickable'
                      ? fileNoLongerChoosableText(shortProvider)
                      : result.message;

                    const isDark = theme.palette.mode === 'dark';
                    const tonePalette = tone.chipColor === 'default'
                      ? null
                      : theme.palette[tone.chipColor];
                    const pillColor = tonePalette ? tonePalette.main : theme.palette.text.secondary;
                    const pillTextColor = tonePalette
                      ? (isDark ? tonePalette.light : tonePalette.dark)
                      : theme.palette.text.secondary;

                    return (
                      <React.Fragment key={rowKey}>
                        <TableRow
                          hover
                          sx={result.scopeWarning ? { '& > td': { borderBottom: 'none' } } : undefined}
                        >
                          <TableCell>
                            <Stack spacing={0.25}>
                              <Typography
                                variant="body2"
                                sx={{
                                  fontFamily: theme.typography.monoFontFamily,
                                  fontWeight: 600,
                                  fontSize: '0.8125rem',
                                }}
                              >
                                {result.identifier}
                              </Typography>
                              <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                                {result.normalizedIdentifier ?? 'No normalized identifier'}
                              </Typography>
                            </Stack>
                          </TableCell>
                          <TableCell>
                            <Stack spacing={0.5}>
                              <Stack
                                direction="row"
                                spacing={0.75}
                                useFlexGap
                                sx={{ alignItems: 'center', flexWrap: 'wrap' }}
                              >
                                <Box
                                  component="span"
                                  sx={{
                                    display: 'inline-flex',
                                    alignItems: 'center',
                                    gap: 0.5,
                                    alignSelf: 'flex-start',
                                    height: 24,
                                    px: 1,
                                    borderRadius: '999px',
                                    border: `1px solid ${alpha(pillColor, isDark ? 0.38 : 0.3)}`,
                                    bgcolor: alpha(pillColor, isDark ? 0.14 : 0.09),
                                    color: pillTextColor,
                                    fontSize: '0.75rem',
                                    fontWeight: 500,
                                    lineHeight: 1.2,
                                    whiteSpace: 'nowrap',
                                    cursor: 'default',
                                    '& svg': {
                                      fontSize: 14,
                                      color: pillColor,
                                    },
                                  }}
                                >
                                  {tone.icon}
                                  {tone.label}
                                </Box>
                                {result.scopeWarning ? (
                                  <Chip
                                    size="small"
                                    color="warning"
                                    variant="outlined"
                                    icon={<WarningAmberIcon sx={{ fontSize: 14 }} />}
                                    label={result.scopeWarning.label}
                                    data-testid={`scope-warning-chip-${rowIndex}`}
                                    sx={{
                                      height: 24,
                                      borderRadius: '999px',
                                      fontSize: '0.75rem',
                                      fontWeight: 500,
                                      '& .MuiChip-label': { px: 1 },
                                    }}
                                  />
                                ) : null}
                              </Stack>
                              {isDuplicateRow ? (
                                <Stack spacing={0.25}>
                                  <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                                    {NOT_TICKABLE_REASON_TEXT.paper_already_in_library(displayProvider)}
                                  </Typography>
                                  {effectiveDocumentId ? (
                                    <Link
                                      component={RouterLink}
                                      to={libraryDocumentPath(effectiveDocumentId)}
                                      variant="caption"
                                      underline="hover"
                                      sx={{ alignSelf: 'flex-start' }}
                                    >
                                      {ADD_LITERATURE_TEXT.openInLibraryToAddFiles}
                                    </Link>
                                  ) : null}
                                </Stack>
                              ) : (
                                <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                                  {statusMessage}
                                </Typography>
                              )}
                            </Stack>
                          </TableCell>
                          <TableCell>
                            {result.filename ? (
                              <Stack spacing={0.25}>
                                <Typography variant="body2" sx={{ fontWeight: 600 }}>
                                  {result.filename}
                                </Typography>
                                <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                                  {result.jobId
                                    ? `Job ${result.jobId}`
                                    : isDuplicateRow
                                      ? 'Existing document'
                                      : result.status === 'resolved' && !listingImportDisabled
                                        ? 'Ready to import'
                                        : result.status === 'imported'
                                          ? result.source?.provider === 'manual_upload'
                                            ? 'Queued upload'
                                            : 'Queued document'
                                          : effectiveDocumentId
                                            ? 'Document available'
                                            : 'Document pending'}
                                </Typography>
                              </Stack>
                            ) : (
                              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                                Not queued
                              </Typography>
                            )}
                          </TableCell>
                          <TableCell>
                            {result.source ? (
                              <Stack spacing={0.25}>
                                <Typography
                                  variant="caption"
                                  sx={{ fontFamily: theme.typography.monoFontFamily }}
                                >
                                  PDF {result.source.pdfArtifactId} / {convertedSourceLabel(result)}
                                </Typography>
                                <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                                  {result.source.viewerMode}
                                </Typography>
                              </Stack>
                            ) : (
                              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                                No local PDF
                              </Typography>
                            )}
                          </TableCell>
                          <TableCell align="right">
                            {canChooseSupplements ? (
                              <Stack direction="row" spacing={1} sx={{ justifyContent: 'flex-end', alignItems: 'center' }}>
                                {selectedForPaperCount > 0 ? (
                                  <Chip
                                    size="small"
                                    color="primary"
                                    variant="outlined"
                                    label={`${selectedForPaperCount} selected`}
                                    sx={{ borderRadius: '999px', height: 22 }}
                                  />
                                ) : null}
                                <Button
                                  size="small"
                                  variant="outlined"
                                  endIcon={isExpanded ? <ExpandLessIcon sx={{ fontSize: 16 }} /> : <ExpandMoreIcon sx={{ fontSize: 16 }} />}
                                  aria-label={`${ADD_LITERATURE_TEXT.chooseSupplements} for ${result.identifier}`}
                                  aria-expanded={isExpanded}
                                  aria-controls={panelId}
                                  onClick={() => handleToggleChooseSupplements(result.identifier)}
                                  disabled={isWorking}
                                  sx={tactileButtonSx}
                                >
                                  {ADD_LITERATURE_TEXT.chooseSupplements}
                                </Button>
                              </Stack>
                            ) : (
                              <Tooltip
                                title={
                                  canOpen
                                    ? 'View in Library'
                                    : result.status === 'resolved' && !isDuplicateRow && !listingImportDisabled
                                      ? 'Ready to import'
                                      : 'No PDF-backed document available'
                                }
                              >
                                <span>
                                  <IconButton
                                    size="small"
                                    color="success"
                                    disabled={!canOpen}
                                    onClick={() => handleViewDocument(effectiveDocumentId, isDuplicateRow)}
                                    aria-label={`View ${result.filename ?? result.identifier} in Library`}
                                  >
                                    <FileOpenIcon sx={{ fontSize: 16 }} />
                                  </IconButton>
                                </span>
                              </Tooltip>
                            )}
                          </TableCell>
                        </TableRow>
                        {result.scopeWarning ? (
                          <TableRow data-testid={`scope-warning-row-${rowIndex}`}>
                            <TableCell
                              colSpan={5}
                              sx={{
                                pt: 0,
                                pb: 1.25,
                                px: 2,
                                borderTop: 'none',
                              }}
                            >
                              <Alert
                                severity="warning"
                                variant="outlined"
                                sx={{
                                  py: 0.5,
                                  borderRadius: '6px',
                                  bgcolor: alpha(theme.palette.warning.main, isDark ? 0.1 : 0.06),
                                  '& .MuiAlert-message': { py: 0.25 },
                                }}
                              >
                                <Typography variant="body2" sx={{ fontSize: '0.8125rem' }}>
                                  {result.scopeWarning.message}
                                </Typography>
                              </Alert>
                            </TableCell>
                          </TableRow>
                        ) : null}
                        {isExpanded ? (
                          <TableRow>
                            <TableCell
                              colSpan={5}
                              sx={{
                                bgcolor: alpha(theme.palette.primary.main, 0.02),
                                py: 1.5,
                                px: 2,
                              }}
                            >
                              <PaperSupplementsPanel
                                panelId={panelId}
                                identifier={result.identifier}
                                entry={listingEntry}
                                displayProvider={displayProvider}
                                selectedByFileId={selectedForPaper}
                                disabled={isWorking}
                                onToggleFile={handleToggleSupplementSelection}
                                onRetry={(targetIdentifier) => {
                                  void loadPaperSourceFiles(targetIdentifier);
                                }}
                              />
                            </TableCell>
                          </TableRow>
                        ) : null}
                      </React.Fragment>
                    );
                  })}
                </TableBody>
              </Table>
            </TableContainer>
          </Paper>

          <PdfJobsPanel
            jobs={jobs}
            loading={jobsLoading}
            onCancelJob={handleCancelJob}
            onOpenPaperFiles={handleOpenPaperFiles}
            resumeConflictMessages={resumeConflictMessages}
            providerShortLabel={providerPresentation?.shortLabel}
            providerLabel={providerPresentation?.displayLabel}
          />
        </Stack>
      </Box>
    </Box>
  );
};

export default AddLiteraturePage;
