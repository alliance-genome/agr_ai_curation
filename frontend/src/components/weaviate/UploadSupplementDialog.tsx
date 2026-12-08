import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  FormHelperText,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  Typography,
  alpha,
  useTheme,
} from '@mui/material';
import {
  Close as CloseIcon,
  CloudUpload as CloudUploadIcon,
  InsertDriveFile as InsertDriveFileIcon,
  PictureAsPdf as PictureAsPdfIcon,
} from '@mui/icons-material';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import {
  AuthenticationError,
  UploadDocumentSupplementError,
  fetchSupplementUploadOptions,
  uploadDocumentSupplement,
  type ProviderSupplementUploadOption,
  type SupplementUploadOptionsResponse,
  type SupplementUploadResponse,
} from '@/services/weaviate';

import { OmittedSheetsNote } from './OmittedSheetsNote';
import {
  DEFAULT_PROVIDER_LABEL,
  LIBRARY_ADD_TEXT,
  TRY_AGAIN_BUTTON_TEXT,
  fewCharactersNote,
  formatByteLimit,
  paperFileLimitRefusalText,
} from './paperFileReasonText';

export const paperUploadOptionsQueryKey = (documentId: string) =>
  ['paper-upload-options', documentId] as const;

export interface UploadSupplementDialogProps {
  open: boolean;
  documentId: string;
  documentTitle?: string | null;
  onClose: () => void;
  /** Called immediately when the upload succeeds (201 ready or 202 processing). */
  onUploaded?: (response: SupplementUploadResponse, fileName: string) => void;
}

interface UploadErrorState {
  message: string;
  code: string | null;
  canRetryLocalOnly: boolean;
  isAuthError: boolean;
  attemptedProviderSave: boolean;
}

interface UploadResultState {
  response: SupplementUploadResponse;
  fileName: string;
}

function isAbortError(error: unknown): boolean {
  return (
    typeof error === 'object'
    && error !== null
    && 'name' in error
    && (error as { name?: unknown }).name === 'AbortError'
  );
}

function normalizeExtension(ext: string): string {
  const trimmed = ext.trim().toLowerCase();
  if (!trimmed) {
    return '';
  }
  return trimmed.startsWith('.') ? trimmed : `.${trimmed}`;
}

function extractFileExtension(fileName: string): string {
  const dotIndex = fileName.lastIndexOf('.');
  if (dotIndex <= 0 || dotIndex === fileName.length - 1) {
    return '';
  }
  return fileName.slice(dotIndex).toLowerCase();
}

export function formatUploadSizeLimit(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return '0 bytes';
  }
  const GiB = 1024 * 1024 * 1024;
  const MiB = 1024 * 1024;
  const KiB = 1024;
  if (bytes >= GiB && bytes % GiB === 0) {
    return `${bytes / GiB} GB`;
  }
  if (bytes >= MiB && bytes % MiB === 0) {
    return `${bytes / MiB} MB`;
  }
  if (bytes >= KiB && bytes % KiB === 0) {
    return `${bytes / KiB} KB`;
  }
  return formatByteLimit(bytes);
}

function formatSelectedFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return '0 B';
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    const kb = bytes / 1024;
    return `${kb >= 10 ? Math.round(kb) : kb.toFixed(1)} KB`;
  }
  const mb = bytes / (1024 * 1024);
  return `${mb >= 10 ? Math.round(mb) : mb.toFixed(1)} MB`;
}

function indefiniteArticle(label: string): 'an' | 'a' {
  return /^[aeiou]/i.test(label.trim()) ? 'an' : 'a';
}

function resolveUploadProviderShortLabel(providerUpload: ProviderSupplementUploadOption): string {
  return (
    providerUpload.provider_short_label?.trim()
    || providerUpload.provider_display_label?.trim()
    || DEFAULT_PROVIDER_LABEL
  );
}

function formatUploadDisabledReason(options: SupplementUploadOptionsResponse): string {
  switch (options.upload_disabled_reason) {
    case 'paper_not_completed':
      return 'Files can be uploaded once this paper has finished processing.';
    case 'import_in_progress':
      return LIBRARY_ADD_TEXT.importStillRunning;
    case 'paper_file_limit':
      return paperFileLimitRefusalText(options.max_files_per_paper);
    default:
      return 'Files cannot be uploaded to this paper right now.';
  }
}

function formatProviderUnavailableNote(providerUpload: ProviderSupplementUploadOption): string {
  const providerLabel = resolveUploadProviderShortLabel(providerUpload);
  switch (providerUpload.unavailable_reason) {
    case 'no_reference_link':
      return `Will be stored locally in AI Curation. Link this paper to ${indefiniteArticle(providerLabel)} ${providerLabel} reference to also save supplements to ${providerLabel}.`;
    case 'no_eligible_group':
      return `Will be stored locally in AI Curation. Your account does not have an eligible upload group for ${providerLabel}.`;
    case 'curator_token_unavailable':
      return `Will be stored locally in AI Curation. Sign in again to also save supplements to ${providerLabel}.`;
    case 'document_source_import_disabled':
    case 'provider_upload_unsupported':
    default:
      return 'Will be stored locally in AI Curation.';
  }
}

export function formatUploadWarning(warning: string): string {
  const trimmed = warning.trim();
  if (trimmed === 'few_characters') {
    return 'This file has very little extractable text.';
  }
  const fewCharsMatch = /^few_characters:(\d+)$/.exec(trimmed);
  if (fewCharsMatch?.[1]) {
    return fewCharactersNote(Number(fewCharsMatch[1]));
  }
  return trimmed;
}

function validateSelectedFile(
  file: File,
  options: SupplementUploadOptionsResponse,
  allowedExtensions: readonly string[],
  rejectedLegacyExtensions: readonly string[],
): string | null {
  const ext = extractFileExtension(file.name);
  if (ext && rejectedLegacyExtensions.includes(ext)) {
    const legacyLabel = rejectedLegacyExtensions.join('/');
    return `Legacy ${legacyLabel} formats are not supported. Please convert to .xlsx, .docx, or .pdf and try again.`;
  }
  if (allowedExtensions.length > 0 && (!ext || !allowedExtensions.includes(ext))) {
    return `"${file.name}" is not a supported file type. Supported formats: ${allowedExtensions.join(', ')}.`;
  }
  if (file.size === 0) {
    return `"${file.name}" is empty and cannot be uploaded.`;
  }
  if (ext === '.pdf') {
    const pdfLimit = options.max_pdf_bytes > 0 ? options.max_pdf_bytes : options.max_upload_bytes;
    if (pdfLimit > 0 && file.size > pdfLimit) {
      return `"${file.name}" exceeds the ${formatUploadSizeLimit(pdfLimit)} PDF size limit.`;
    }
  } else if (options.max_upload_bytes > 0 && file.size > options.max_upload_bytes) {
    return `"${file.name}" exceeds the ${formatUploadSizeLimit(options.max_upload_bytes)} upload size limit.`;
  }
  return null;
}

const UploadSupplementDialog: React.FC<UploadSupplementDialogProps> = ({
  open,
  documentId,
  documentTitle,
  onClose,
  onUploaded,
}) => {
  const theme = useTheme();
  const queryClient = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const uploadAbortControllerRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const initializedOptionsKeyRef = useRef<string | null>(null);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [saveToProvider, setSaveToProvider] = useState(false);
  const [selectedGroup, setSelectedGroup] = useState('');
  const [serverEligibleGroups, setServerEligibleGroups] = useState<string[] | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<UploadErrorState | null>(null);
  const [uploadResult, setUploadResult] = useState<UploadResultState | null>(null);
  const [isDragging, setIsDragging] = useState(false);

  const optionsQuery = useQuery({
    queryKey: paperUploadOptionsQueryKey(documentId),
    queryFn: ({ signal }) => fetchSupplementUploadOptions(documentId, signal),
    enabled: open && Boolean(documentId),
    retry: false,
    refetchOnWindowFocus: false,
  });

  const options = optionsQuery.data ?? null;

  const allowedExtensions = useMemo(
    () => (options?.allowed_extensions ?? []).map(normalizeExtension).filter(Boolean),
    [options?.allowed_extensions],
  );
  const rejectedLegacyExtensions = useMemo(
    () => (options?.rejected_legacy_extensions ?? []).map(normalizeExtension).filter(Boolean),
    [options?.rejected_legacy_extensions],
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      uploadAbortControllerRef.current?.abort();
      uploadAbortControllerRef.current = null;
    };
  }, []);

  // Reset transient state when the dialog closes or targets another document.
  useEffect(() => {
    if (!open) {
      uploadAbortControllerRef.current?.abort();
      uploadAbortControllerRef.current = null;
      initializedOptionsKeyRef.current = null;
      setSelectedFile(null);
      setValidationError(null);
      setSaveToProvider(false);
      setSelectedGroup('');
      setServerEligibleGroups(null);
      setUploading(false);
      setUploadError(null);
      setUploadResult(null);
      setIsDragging(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  }, [open]);

  useEffect(() => {
    uploadAbortControllerRef.current?.abort();
    uploadAbortControllerRef.current = null;
    initializedOptionsKeyRef.current = null;
    setSelectedFile(null);
    setValidationError(null);
    setSaveToProvider(false);
    setSelectedGroup('');
    setServerEligibleGroups(null);
    setUploading(false);
    setUploadError(null);
    setUploadResult(null);
    setIsDragging(false);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  }, [documentId]);

  // Initialize provider checkbox & group once per dialog open + document when options arrive.
  useEffect(() => {
    if (!open || !options) {
      return;
    }
    const initKey = `${documentId}:${options.provider_upload.provider ?? ''}:${options.provider_upload.available}`;
    if (initializedOptionsKeyRef.current === initKey) {
      return;
    }
    initializedOptionsKeyRef.current = initKey;
    const providerOpt = options.provider_upload;
    const initialChecked = Boolean(
      providerOpt.supported && providerOpt.available && providerOpt.default_checked,
    );
    setSaveToProvider(initialChecked);
    if (providerOpt.default_group) {
      setSelectedGroup(providerOpt.default_group);
    } else if (providerOpt.eligible_groups.length === 1) {
      setSelectedGroup(providerOpt.eligible_groups[0] ?? '');
    } else {
      setSelectedGroup('');
    }
  }, [documentId, open, options]);

  const providerUpload = options?.provider_upload ?? null;
  const providerShortLabel = providerUpload
    ? resolveUploadProviderShortLabel(providerUpload)
    : DEFAULT_PROVIDER_LABEL;
  const effectiveEligibleGroups = useMemo<readonly string[]>(() => {
    if (serverEligibleGroups !== null) {
      return serverEligibleGroups;
    }
    return providerUpload?.eligible_groups ?? [];
  }, [providerUpload?.eligible_groups, serverEligibleGroups]);

  useEffect(() => {
    if (
      selectedGroup
      && (effectiveEligibleGroups.length === 0 || !effectiveEligibleGroups.includes(selectedGroup))
    ) {
      setSelectedGroup('');
    }
  }, [effectiveEligibleGroups, selectedGroup]);

  const providerGroupsUnavailable =
    Boolean(providerUpload?.supported && providerUpload.available)
    && effectiveEligibleGroups.length === 0;
  const requiresGroupChoice =
    Boolean(providerUpload?.supported && providerUpload.available)
    && saveToProvider
    && effectiveEligibleGroups.length > 1;
  const singleGroupLabel =
    providerUpload?.supported && providerUpload.available && effectiveEligibleGroups.length === 1
      ? (
          serverEligibleGroups !== null
            ? (effectiveEligibleGroups[0] || null)
            : (providerUpload.default_group?.trim() || effectiveEligibleGroups[0] || null)
        )
      : null;

  const isProcessingAccepted = uploadResult?.response.status === 'processing';
  const inputsDisabled = uploading || !options?.can_upload || isProcessingAccepted;

  const handleFileChosen = useCallback(
    (file: File | null) => {
      if (!file || !options || inputsDisabled) {
        return;
      }
      setUploadError(null);
      setUploadResult(null);
      const clientValidationError = validateSelectedFile(
        file,
        options,
        allowedExtensions,
        rejectedLegacyExtensions,
      );
      if (clientValidationError) {
        setSelectedFile(null);
        setValidationError(clientValidationError);
        if (fileInputRef.current) {
          fileInputRef.current.value = '';
        }
        return;
      }
      setValidationError(null);
      setSelectedFile(file);
    },
    [allowedExtensions, inputsDisabled, options, rejectedLegacyExtensions],
  );

  const handleFileInputChange = useCallback(
    (event: React.ChangeEvent<HTMLInputElement>) => {
      const file = event.target.files?.[0] ?? null;
      // Clear native input value immediately so choosing A -> dropping B -> choosing A again
      // still fires onChange cleanly.
      event.target.value = '';
      handleFileChosen(file);
    },
    [handleFileChosen],
  );

  const handleClearFile = useCallback(() => {
    if (uploading) {
      return;
    }
    setSelectedFile(null);
    setValidationError(null);
    setUploadError(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  }, [uploading]);

  const handleDragOver = useCallback(
    (event: React.DragEvent<HTMLDivElement>) => {
      event.preventDefault();
      if (!inputsDisabled && !isDragging) {
        setIsDragging(true);
      }
    },
    [inputsDisabled, isDragging],
  );

  const handleDragLeave = useCallback((event: React.DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setIsDragging(false);
  }, []);

  const handleDrop = useCallback(
    (event: React.DragEvent<HTMLDivElement>) => {
      event.preventDefault();
      setIsDragging(false);
      if (inputsDisabled) {
        return;
      }
      const droppedItems = Array.from(event.dataTransfer?.items ?? []);
      const containsDirectory = droppedItems.some((item) => {
        const entryGetter = (
          item as DataTransferItem & { webkitGetAsEntry?: () => { isDirectory?: boolean } | null }
        ).webkitGetAsEntry;
        return typeof entryGetter === 'function' && entryGetter.call(item)?.isDirectory === true;
      });
      if (containsDirectory) {
        setSelectedFile(null);
        setUploadError(null);
        setUploadResult(null);
        setValidationError('Folders cannot be uploaded. Please drop a single supported file.');
        if (fileInputRef.current) {
          fileInputRef.current.value = '';
        }
        return;
      }

      const droppedFiles = Array.from(event.dataTransfer?.files ?? []);
      if (droppedFiles.length > 1) {
        setSelectedFile(null);
        setUploadError(null);
        setUploadResult(null);
        setValidationError('Please drop one file at a time.');
        if (fileInputRef.current) {
          fileInputRef.current.value = '';
        }
        return;
      }

      handleFileChosen(droppedFiles[0] ?? null);
    },
    [handleFileChosen, inputsDisabled],
  );

  const submitUpload = useCallback(
    async (saveToProviderOverride?: boolean) => {
      if (!selectedFile || uploading || !options?.can_upload) {
        return;
      }
      const effectiveSaveToProvider =
        saveToProviderOverride !== undefined
          ? saveToProviderOverride
          : Boolean(
              providerUpload?.supported
              && providerUpload.available
              && !providerGroupsUnavailable
              && saveToProvider,
            );

      if (effectiveSaveToProvider && effectiveEligibleGroups.length === 0) {
        return;
      }

      const resolvedGroupId = effectiveSaveToProvider
        ? (
            selectedGroup.trim()
            || (effectiveEligibleGroups.length === 1
              ? (
                  serverEligibleGroups !== null
                    ? (effectiveEligibleGroups[0] ?? '')
                    : (providerUpload?.default_group?.trim() || effectiveEligibleGroups[0] || '')
                )
              : '')
          )
        : '';

      if (effectiveSaveToProvider && effectiveEligibleGroups.length > 1 && !resolvedGroupId) {
        setUploadError({
          message: `Select a group before saving to ${providerShortLabel}.`,
          code: 'multiple_active_groups',
          canRetryLocalOnly: false,
          isAuthError: false,
          attemptedProviderSave: true,
        });
        return;
      }

      uploadAbortControllerRef.current?.abort();
      const controller = new AbortController();
      uploadAbortControllerRef.current = controller;

      const targetFile = selectedFile;
      setUploading(true);
      setUploadError(null);
      setUploadResult(null);

      try {
        const response = await uploadDocumentSupplement(documentId, {
          file: targetFile,
          saveToProvider: effectiveSaveToProvider,
          groupId: resolvedGroupId || null,
          signal: controller.signal,
        });
        if (controller.signal.aborted || !mountedRef.current) {
          return;
        }
        setUploadResult({ response, fileName: targetFile.name });
        setSelectedFile(null);
        setValidationError(null);
        if (fileInputRef.current) {
          fileInputRef.current.value = '';
        }
        onUploaded?.(response, targetFile.name);
        void queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(documentId) });
      } catch (error) {
        if (controller.signal.aborted || !mountedRef.current || isAbortError(error)) {
          return;
        }
        if (error instanceof UploadDocumentSupplementError) {
          const isAuthError =
            error.httpStatus === 401
            || error.code === 'login_expired'
            || error.code === 'document_source_curator_token_unavailable';
          if (error.hasEligibleGroups || error.code === 'unauthorized_group') {
            setServerEligibleGroups([...error.eligibleGroups]);
            if (error.eligibleGroups.length === 0) {
              setSaveToProvider(false);
            }
          }
          if (
            error.code === 'multiple_active_groups'
            || error.code === 'unauthorized_group'
            || (error.hasEligibleGroups && !error.eligibleGroups.includes(selectedGroup))
          ) {
            setSelectedGroup('');
          }
          setUploadError({
            message:
              error.message
              || (isAuthError
                ? `Your sign-in expired. Sign in again to save to ${providerShortLabel}.`
                : 'Could not upload this file. Please try again.'),
            code: error.code,
            canRetryLocalOnly: error.canRetryLocalOnly && effectiveSaveToProvider,
            isAuthError,
            attemptedProviderSave: effectiveSaveToProvider,
          });
        } else if (error instanceof AuthenticationError) {
          setUploadError({
            message: 'Your sign-in expired. Please sign in again to upload files.',
            code: 'login_expired',
            canRetryLocalOnly: false,
            isAuthError: true,
            attemptedProviderSave: effectiveSaveToProvider,
          });
        } else {
          setUploadError({
            message:
              error instanceof Error && error.message
                ? error.message
                : 'Could not upload this file. Please try again.',
            code: null,
            canRetryLocalOnly: false,
            isAuthError: false,
            attemptedProviderSave: effectiveSaveToProvider,
          });
        }
      } finally {
        if (uploadAbortControllerRef.current === controller) {
          uploadAbortControllerRef.current = null;
        }
        if (mountedRef.current) {
          setUploading(false);
        }
      }
    },
    [
      documentId,
      effectiveEligibleGroups,
      onUploaded,
      options?.can_upload,
      providerGroupsUnavailable,
      providerShortLabel,
      providerUpload?.available,
      providerUpload?.default_group,
      providerUpload?.supported,
      queryClient,
      saveToProvider,
      selectedFile,
      selectedGroup,
      serverEligibleGroups,
      uploading,
    ],
  );

  const handleDialogClose = useCallback(() => {
    if (uploading) {
      return;
    }
    onClose();
  }, [onClose, uploading]);

  const sizeLimitSummary = useMemo(() => {
    if (!options) {
      return '';
    }
    const generalLimit = formatUploadSizeLimit(options.max_upload_bytes);
    const pdfLimit = formatUploadSizeLimit(options.max_pdf_bytes);
    const slotText =
      options.remaining_file_slots === 1
        ? '1 file slot remaining'
        : `${options.remaining_file_slots.toLocaleString('en-US')} file slots remaining`;
    if (options.max_pdf_bytes > 0 && options.max_pdf_bytes !== options.max_upload_bytes) {
      return `Up to ${generalLimit} (PDFs up to ${pdfLimit}) • ${slotText}`;
    }
    return `Up to ${generalLimit} • ${slotText}`;
  }, [options]);

  const canSubmit =
    Boolean(selectedFile)
    && Boolean(options?.can_upload)
    && !uploading
    && !isProcessingAccepted
    && !(requiresGroupChoice && !selectedGroup.trim());

  const formattedWarnings = useMemo(
    () => (uploadResult?.response.warnings ?? []).map(formatUploadWarning).filter(Boolean),
    [uploadResult?.response.warnings],
  );

  const optionsErrorIsAuth = optionsQuery.error instanceof AuthenticationError;

  return (
    <Dialog
      open={open}
      onClose={uploading ? undefined : handleDialogClose}
      aria-labelledby="upload-supplement-dialog-title"
      maxWidth="sm"
      fullWidth
    >
      <Box
        sx={{
          display: 'flex',
          alignItems: 'flex-start',
          justifyContent: 'space-between',
          gap: 1,
          pr: 2,
          pt: 1.5,
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          <DialogTitle id="upload-supplement-dialog-title" sx={{ py: 0.5, pr: 1 }}>
            Upload supplemental file
          </DialogTitle>
          {documentTitle ? (
            <Typography
              variant="caption"
              color="text.secondary"
              noWrap
              sx={{ display: 'block', px: 3, pb: 1 }}
              title={documentTitle}
            >
              {documentTitle}
            </Typography>
          ) : (
            <Box sx={{ pb: 1 }} />
          )}
        </Box>
        <IconButton
          size="small"
          onClick={handleDialogClose}
          disabled={uploading}
          aria-label="Close upload supplemental file dialog"
          sx={{ mt: 0.5, flexShrink: 0 }}
        >
          <CloseIcon fontSize="small" />
        </IconButton>
      </Box>

      <DialogContent dividers>
        {optionsQuery.isPending ? (
          <Stack direction="row" spacing={1.5} sx={{ alignItems: 'center', py: 2 }}>
            <CircularProgress size={18} />
            <Typography variant="body2">Checking upload options...</Typography>
          </Stack>
        ) : optionsQuery.isError ? (
          <Alert
            severity="warning"
            action={
              optionsErrorIsAuth ? undefined : (
                <Button size="small" color="inherit" onClick={() => void optionsQuery.refetch()}>
                  {TRY_AGAIN_BUTTON_TEXT}
                </Button>
              )
            }
          >
            {optionsErrorIsAuth
              ? 'Sign in again to upload files to this paper.'
              : 'Could not load upload options for this paper.'}
          </Alert>
        ) : options ? (
          <Stack spacing={2}>
            {!options.can_upload && !isProcessingAccepted ? (
              <Alert
                severity={options.upload_disabled_reason === 'paper_file_limit' ? 'warning' : 'info'}
              >
                {formatUploadDisabledReason(options)}
              </Alert>
            ) : null}

            {uploadResult ? (
              <Stack spacing={1.25}>
                <Alert
                  severity={uploadResult.response.status === 'ready' ? 'success' : 'info'}
                >
                  {uploadResult.response.status === 'ready'
                    ? `"${uploadResult.fileName}" was added to this paper.`
                    : `"${uploadResult.fileName}" was accepted and is processing in the background. You can follow progress in Files and PDF Jobs.`}
                  {uploadResult.response.saved_to_provider
                    ? ` Also saved to ${providerShortLabel}.`
                    : ''}
                </Alert>
                <OmittedSheetsNote
                  summary={uploadResult.response.file?.sheet_summary}
                  variant="banner"
                  sx={{ mb: 0 }}
                />
                {formattedWarnings.length > 0 ? (
                  <Alert severity="warning">
                    <Stack spacing={0.5}>
                      {formattedWarnings.map((warningText, index) => (
                        <Typography key={`${warningText}-${index}`} variant="body2">
                          {warningText}
                        </Typography>
                      ))}
                    </Stack>
                  </Alert>
                ) : null}
              </Stack>
            ) : null}

            <Paper
              variant="outlined"
              data-testid="supplement-upload-dropzone"
              onDragOver={handleDragOver}
              onDragEnter={handleDragOver}
              onDragLeave={handleDragLeave}
              onDrop={handleDrop}
              sx={{
                p: 2.5,
                borderRadius: 1,
                borderStyle: 'dashed',
                borderColor: inputsDisabled
                  ? 'divider'
                  : isDragging
                    ? 'primary.main'
                    : alpha(theme.palette.primary.main, 0.55),
                bgcolor: inputsDisabled
                  ? 'action.disabledBackground'
                  : isDragging
                    ? alpha(theme.palette.primary.main, 0.08)
                    : alpha(theme.palette.background.paper, 0.55),
                textAlign: 'center',
                transition: 'border-color 150ms ease, background-color 150ms ease',
              }}
            >
              <Stack spacing={1} sx={{ alignItems: 'center' }}>
                <CloudUploadIcon color={inputsDisabled ? 'disabled' : 'primary'} />
                <Typography variant="body2" sx={{ fontWeight: 600 }}>
                  Drop a supplemental file here or choose from your computer
                </Typography>
                {allowedExtensions.length > 0 ? (
                  <Typography variant="caption" color="text.secondary">
                    Supported formats: {allowedExtensions.join(', ')}
                  </Typography>
                ) : null}
                {sizeLimitSummary ? (
                  <Typography variant="caption" color="text.secondary">
                    {sizeLimitSummary}
                  </Typography>
                ) : null}
                <Button
                  variant="outlined"
                  size="small"
                  component="label"
                  startIcon={<CloudUploadIcon fontSize="small" />}
                  disabled={inputsDisabled}
                >
                  Choose file
                  <input
                    ref={fileInputRef}
                    hidden
                    type="file"
                    aria-label="Choose supplemental file"
                    accept={allowedExtensions.join(',')}
                    disabled={inputsDisabled}
                    onChange={handleFileInputChange}
                  />
                </Button>
              </Stack>
            </Paper>

            {selectedFile ? (
              <Paper
                variant="outlined"
                data-testid="selected-supplement-file"
                sx={{
                  px: 1.5,
                  py: 1,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 1,
                }}
              >
                <Stack direction="row" spacing={1} sx={{ alignItems: 'center', minWidth: 0 }}>
                  {extractFileExtension(selectedFile.name) === '.pdf' ? (
                    <PictureAsPdfIcon fontSize="small" color="error" />
                  ) : (
                    <InsertDriveFileIcon fontSize="small" color="primary" />
                  )}
                  <Box sx={{ minWidth: 0 }}>
                    <Typography variant="body2" noWrap sx={{ fontWeight: 600 }} title={selectedFile.name}>
                      {selectedFile.name}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      {formatSelectedFileSize(selectedFile.size)}
                    </Typography>
                  </Box>
                </Stack>
                <IconButton
                  size="small"
                  onClick={handleClearFile}
                  disabled={uploading}
                  aria-label="Clear selected file"
                >
                  <CloseIcon fontSize="small" />
                </IconButton>
              </Paper>
            ) : null}

            {validationError ? (
              <Alert severity="warning">{validationError}</Alert>
            ) : null}

            {providerUpload ? (
              providerUpload.supported && providerUpload.available ? (
                <Paper variant="outlined" sx={{ p: 1.5 }}>
                  <Stack spacing={1}>
                    <FormControlLabel
                      control={(
                        <Checkbox
                          size="small"
                          checked={saveToProvider && !providerGroupsUnavailable}
                          disabled={inputsDisabled || providerGroupsUnavailable}
                          onChange={(event) => {
                            setSaveToProvider(event.target.checked);
                            setUploadError(null);
                          }}
                        />
                      )}
                      label={
                        singleGroupLabel
                          ? `Also save to ${providerShortLabel} (${singleGroupLabel})`
                          : `Also save to ${providerShortLabel}`
                      }
                    />
                    <Typography variant="caption" color="text.secondary" sx={{ pl: 3.5, mt: -0.5 }}>
                      {providerGroupsUnavailable
                        ? `No eligible upload group is available for ${providerShortLabel}; this file will be stored locally in AI Curation.`
                        : `Uploads the supplement to ${providerShortLabel} for your group and triggers conversion; uncheck to store only in AI Curation.`}
                    </Typography>
                    {requiresGroupChoice ? (
                      <FormControl size="small" fullWidth disabled={inputsDisabled} sx={{ mt: 0.5 }}>
                        <InputLabel id="upload-supplement-group-label">Group</InputLabel>
                        <Select
                          labelId="upload-supplement-group-label"
                          label="Group"
                          value={selectedGroup}
                          onChange={(event) => {
                            setSelectedGroup(String(event.target.value));
                            setUploadError(null);
                          }}
                        >
                          {effectiveEligibleGroups.map((group) => (
                            <MenuItem key={group} value={group}>
                              {group}
                            </MenuItem>
                          ))}
                        </Select>
                        {!selectedGroup ? (
                          <FormHelperText>
                            {`Choose which group to upload under in ${providerShortLabel}.`}
                          </FormHelperText>
                        ) : null}
                      </FormControl>
                    ) : null}
                  </Stack>
                </Paper>
              ) : (
                <Typography variant="body2" color="text.secondary" data-testid="provider-upload-note">
                  {providerUpload.supported
                    ? formatProviderUnavailableNote(providerUpload)
                    : 'Will be stored locally in AI Curation.'}
                </Typography>
              )
            ) : null}

            {uploadError ? (
              <Alert severity={uploadError.canRetryLocalOnly ? 'warning' : 'error'}>
                <Stack spacing={1}>
                  <Typography variant="body2">{uploadError.message}</Typography>
                  {uploadError.isAuthError
                    && uploadError.attemptedProviderSave
                    && !uploadError.canRetryLocalOnly ? (
                      <Typography variant="caption">
                        {`You can also uncheck "Also save to ${providerShortLabel}" to upload locally in AI Curation.`}
                      </Typography>
                    ) : null}
                  {uploadError.canRetryLocalOnly && selectedFile ? (
                    <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap', pt: 0.5 }}>
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        disabled={uploading || providerGroupsUnavailable}
                        onClick={() => void submitUpload(true)}
                      >
                        {`Retry with ${providerShortLabel}`}
                      </Button>
                      <Button
                        size="small"
                        variant="contained"
                        color="primary"
                        disabled={uploading}
                        onClick={() => void submitUpload(false)}
                      >
                        Upload locally only
                      </Button>
                    </Stack>
                  ) : null}
                </Stack>
              </Alert>
            ) : null}
          </Stack>
        ) : null}
      </DialogContent>

      <DialogActions sx={{ px: 3, py: 1.5 }}>
        <Button onClick={handleDialogClose} disabled={uploading}>
          {uploadResult ? 'Done' : 'Cancel'}
        </Button>
        {!isProcessingAccepted ? (
          <Button
            variant="contained"
            disabled={!canSubmit}
            onClick={() => void submitUpload()}
            startIcon={uploading ? <CircularProgress size={14} color="inherit" /> : undefined}
          >
            {uploading ? 'Uploading...' : 'Upload'}
          </Button>
        ) : null}
      </DialogActions>
    </Dialog>
  );
};

export default UploadSupplementDialog;
