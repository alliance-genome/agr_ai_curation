import React from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  Grid,
  IconButton,
  Paper,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  Close,
  Refresh as RefreshIcon,
} from '@mui/icons-material';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  broadcastDocumentReferenceChanged,
  dispatchDocumentsListInvalidated,
  DocumentDetailData,
  DocumentSummary,
  fetchDocumentSourceProviderConfiguration,
  findLibraryDocumentReference,
  isActiveDocumentStatus,
  linkLibraryDocumentReference,
  subscribeDocumentReferenceChanged,
  unlinkLibraryDocumentReference,
  useDocument,
} from '../../services/weaviate';
import {
  documentSourceProviderLabel,
  formatExternalIdsText,
} from '../../utils/documentSourcePresentation';
import DocumentReferenceControl, {
  type DocumentReferenceActions,
  type DocumentReferenceTarget,
} from '@/features/curation/workspace/DocumentReferenceControl';
import DeleteDocumentDialog, { getPaperDisplayName } from './DeleteDocumentDialog';
import DocumentFilesSection, {
  documentSourceProviderConfigQueryKey,
  listedProviderLabel,
  paperActiveJobsQueryKey,
  paperFilesQueryKey,
  paperSourceFilesQueryKey,
  paperUploadOptionsQueryKey,
} from './DocumentFilesSection';
import { resolveSupplementProviderShortLabel } from './paperFileReasonText';

interface DocumentDetailsDialogProps {
  open: boolean;
  documentId: string | null;
  documentSummary?: DocumentSummary;
  focusSection?: 'files' | null;
  onClose: () => void;
  onDelete?: (id: string) => Promise<void> | void;
  onReembed?: (id: string) => Promise<void> | void;
  onRefreshRequested?: () => Promise<void> | void;
  disableActions?: boolean;
}

const formatFileSize = (bytes?: number | null): string => {
  if (bytes === undefined || bytes === null) {
    return '—';
  }
  if (!Number.isFinite(bytes) || bytes < 0) {
    return '—';
  }
  if (bytes === 0) {
    return '0 Bytes';
  }
  const k = 1024;
  const sizeNames = ['Bytes', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  const value = bytes / Math.pow(k, i);
  return `${value.toFixed(value >= 100 ? 0 : value >= 10 ? 1 : 2)} ${sizeNames[i]}`;
};

const formatDateTime = (value?: string | Date | null): string => {
  if (!value) {
    return '—';
  }
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value instanceof Date ? value.toISOString() : String(value);
  }
  return date.toLocaleString();
};

const getStatusColor = (
  status: string | null | undefined
): 'default' | 'primary' | 'success' | 'error' => {
  switch (status) {
    case 'completed':
      return 'success';
    case 'failed':
      return 'error';
    case 'processing':
    case 'parsing':
    case 'chunking':
    case 'embedding':
    case 'storing':
      return 'primary';
    default:
      return 'default';
  }
};

const DocumentDetailsDialog: React.FC<DocumentDetailsDialogProps> = ({
  open,
  documentId,
  documentSummary,
  focusSection = null,
  onClose,
  onDelete,
  onReembed,
  onRefreshRequested,
  disableActions = false,
}) => {
  const queryClient = useQueryClient();
  const [actionError, setActionError] = React.useState<string | null>(null);
  const [actionLoading, setActionLoading] = React.useState(false);
  const [deleteConfirmOpen, setDeleteConfirmOpen] = React.useState(false);
  const [deleting, setDeleting] = React.useState(false);
  const deleteInFlightRef = React.useRef(false);
  const deleteConfirmConsumedRef = React.useRef(true);
  const [filesSectionNode, setFilesSectionNode] = React.useState<HTMLDivElement | null>(null);
  const focusedFilesForDocRef = React.useRef<string | null>(null);

  React.useEffect(() => {
    if (!open) {
      deleteConfirmConsumedRef.current = true;
      setDeleteConfirmOpen(false);
      setActionError(null);
    }
  }, [open]);

  React.useEffect(() => {
    deleteConfirmConsumedRef.current = true;
    setDeleteConfirmOpen(false);
    setActionError(null);
  }, [documentId]);

  const placeholderData = React.useMemo<DocumentDetailData | undefined>(() => {
    if (!documentSummary) {
      return undefined;
    }
    return {
      document: documentSummary,
    };
  }, [documentSummary]);

  const {
    data,
    isLoading,
    isFetching,
    error,
    refetch,
  } = useDocument(documentId ?? '', {
    enabled: open && !!documentId,
    placeholderData,
    refetchOnWindowFocus: false,
  });

  const details = data ?? placeholderData ?? null;
  const fetchErrorMessage = error instanceof Error ? error.message : null;
  const isInitialLoading = !details && (isLoading || isFetching);

  const focusFilesSection = React.useCallback((force = false) => {
    if (!open || focusSection !== 'files' || !documentId || !details || !filesSectionNode) {
      return;
    }
    if (!force && focusedFilesForDocRef.current === documentId) {
      return;
    }
    focusedFilesForDocRef.current = documentId;
    filesSectionNode.scrollIntoView?.({ block: 'nearest' });
    filesSectionNode.focus?.({ preventScroll: true });
  }, [open, focusSection, documentId, details, filesSectionNode]);

  React.useEffect(() => {
    if (!open || focusSection !== 'files') {
      focusedFilesForDocRef.current = null;
      return;
    }
    focusFilesSection(false);
  }, [open, focusSection, focusFilesSection]);

  const handleDialogEntered = React.useCallback(() => {
    if (
      open
      && focusSection === 'files'
      && documentId
      && details
      && filesSectionNode
      && !filesSectionNode.contains(document.activeElement)
    ) {
      focusFilesSection(true);
    }
  }, [open, focusSection, documentId, details, filesSectionNode, focusFilesSection]);

  const handleManualRefresh = React.useCallback(() => {
    if (!documentId) {
      return;
    }
    refetch();
    // The Files section too; this asks the provider again on purpose.
    void queryClient.invalidateQueries({ queryKey: paperFilesQueryKey(documentId) });
    void queryClient.invalidateQueries({ queryKey: paperSourceFilesQueryKey(documentId) });
    void queryClient.invalidateQueries({ queryKey: paperActiveJobsQueryKey(documentId) });
    void queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(documentId) });
  }, [documentId, queryClient, refetch]);

  const onRefreshRequestedRef = React.useRef(onRefreshRequested);
  onRefreshRequestedRef.current = onRefreshRequested;
  const openRef = React.useRef(open);
  openRef.current = open;
  const activeDocumentIdRef = React.useRef(documentId);
  activeDocumentIdRef.current = documentId;

  const handleFilesChanged = React.useCallback(() => {
    if (!documentId) {
      return;
    }
    void queryClient.invalidateQueries({ queryKey: ['document', documentId] });
    if (onRefreshRequestedRef.current) {
      void onRefreshRequestedRef.current();
    }
  }, [documentId, queryClient]);

  const handleReembed = React.useCallback(async () => {
    if (!documentId || !onReembed) {
      return;
    }
    setActionError(null);
    setActionLoading(true);
    try {
      await onReembed(documentId);
      await refetch({ throwOnError: true });
      if (onRefreshRequested) {
        await onRefreshRequested();
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to re-embed document';
      setActionError(message);
    } finally {
      setActionLoading(false);
    }
  }, [documentId, onReembed, onRefreshRequested, refetch]);

  const documentTitle = details?.document.filename ?? 'Document details';
  const paperDisplayName = getPaperDisplayName(details?.document);
  const processingStatusCurrent = details?.document.processingStatus ?? null;
  const sourceProvenance = details?.document.sourceProvenance ?? null;
  const referenceLink = details?.document.referenceLink ?? null;
  const isImportedDocument = Boolean(sourceProvenance?.provider);

  const providerConfigQuery = useQuery({
    queryKey: documentSourceProviderConfigQueryKey(),
    queryFn: ({ signal }) => fetchDocumentSourceProviderConfiguration({ signal }),
    enabled: open && Boolean(documentId) && Boolean(details) && !isImportedDocument,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const referenceControlPresentation = React.useMemo(() => {
    if (isImportedDocument) {
      return sourceProvenance?.providerMetadata ?? (
        sourceProvenance?.provider ? { displayLabel: sourceProvenance.provider } : null
      );
    }
    return providerConfigQuery.data?.presentation ?? null;
  }, [isImportedDocument, providerConfigQuery.data?.presentation, sourceProvenance]);

  const providerMatchesLink =
    !referenceLink
    || providerConfigQuery.data?.provider?.trim().toLowerCase() === referenceLink.provider.trim().toLowerCase();
  const linkedProviderActive = Boolean(
    !isImportedDocument
    && referenceLink
    && providerConfigQuery.data?.importEnabled === true
    && providerMatchesLink,
  );
  const filesProviderLabel = isImportedDocument
    ? listedProviderLabel(sourceProvenance)
    : linkedProviderActive
      ? (providerConfigQuery.data?.presentation?.displayLabel?.trim() || null)
      : null;
  const filesProviderShortLabel = isImportedDocument
    ? resolveSupplementProviderShortLabel(sourceProvenance)
    : linkedProviderActive
      ? (
          providerConfigQuery.data?.presentation?.shortLabel?.trim()
          || providerConfigQuery.data?.presentation?.displayLabel?.trim()
          || null
        )
      : null;
  const filesProviderReferenceKey = isImportedDocument
    ? (sourceProvenance?.referenceCurie ?? null)
    : linkedProviderActive
      ? (referenceLink?.referenceCurie ?? null)
      : null;
  const referenceShortLabel = isImportedDocument
    ? (sourceProvenance?.providerMetadata?.shortLabel?.trim() || null)
    : (providerMatchesLink ? (providerConfigQuery.data?.presentation?.shortLabel?.trim() || null) : null);
  const referenceFieldLabel = referenceShortLabel ? `${referenceShortLabel} Reference` : 'Reference';

  const referenceTarget = React.useMemo<DocumentReferenceTarget>(() => ({
    title: details?.document.title ?? null,
    filename: details?.document.filename ?? null,
    reference_curie: isImportedDocument
      ? (sourceProvenance?.referenceCurie ?? null)
      : (referenceLink?.referenceCurie ?? null),
    reference_source: isImportedDocument
      ? 'imported'
      : referenceLink
        ? 'curator_link'
        : null,
    provider_supplement_count: referenceLink?.providerSupplementCount ?? 0,
  }), [
    details?.document.filename,
    details?.document.title,
    isImportedDocument,
    referenceLink,
    sourceProvenance?.referenceCurie,
  ]);

  const referenceActions = React.useMemo<DocumentReferenceActions>(() => ({
    find: (identifier) => findLibraryDocumentReference(documentId ?? '', identifier),
    link: (identifier) => linkLibraryDocumentReference(documentId ?? '', identifier),
    unlink: () => unlinkLibraryDocumentReference(documentId ?? ''),
    refreshProviderSupplementCount: async () => {
      const result = await refetch({ throwOnError: true });
      return result?.data?.document.referenceLink?.providerSupplementCount;
    },
  }), [documentId, refetch]);

  const handleReferenceChanged = React.useCallback(async () => {
    if (!documentId) {
      return;
    }
    let directRefreshPromise: Promise<void> | undefined;
    dispatchDocumentsListInvalidated(
      onRefreshRequestedRef.current
        ? () => {
            directRefreshPromise = Promise.resolve(onRefreshRequestedRef.current?.());
          }
        : undefined,
    );
    broadcastDocumentReferenceChanged(documentId);

    const stillShowingDocument = openRef.current && activeDocumentIdRef.current === documentId;
    const invalidationsPromise = Promise.all([
      queryClient.invalidateQueries({ queryKey: ['documents'] }),
      stillShowingDocument
        ? queryClient.invalidateQueries({ queryKey: ['document', documentId], refetchType: 'none' })
        : queryClient.invalidateQueries({ queryKey: ['document', documentId] }),
      queryClient.invalidateQueries({ queryKey: ['curation-workspace'] }),
      queryClient.invalidateQueries({ queryKey: ['curation-session-list'] }),
      queryClient.invalidateQueries({ queryKey: ['curation-flow-run-sessions'] }),
      queryClient.invalidateQueries({ queryKey: ['curation-next-session'] }),
      queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(documentId) }),
      queryClient
        .cancelQueries({ queryKey: paperSourceFilesQueryKey(documentId) })
        .then(() => {
          queryClient.removeQueries({ queryKey: paperSourceFilesQueryKey(documentId) });
        }),
    ]);

    const results = await Promise.allSettled([
      invalidationsPromise,
      stillShowingDocument ? refetch({ throwOnError: true }) : Promise.resolve(),
      directRefreshPromise ?? Promise.resolve(),
    ]);

    const rejected = results.find(
      (result): result is PromiseRejectedResult => result.status === 'rejected',
    );
    if (rejected) {
      throw rejected.reason;
    }
  }, [documentId, queryClient, refetch]);

  React.useEffect(() => {
    if (!open || !documentId) {
      return;
    }
    return subscribeDocumentReferenceChanged((changedDocumentId) => {
      if (changedDocumentId !== documentId) {
        return;
      }
      void queryClient.invalidateQueries({
        queryKey: ['document', documentId],
        refetchType: 'none',
      });
      void queryClient.invalidateQueries({
        queryKey: paperUploadOptionsQueryKey(documentId),
      });
      void queryClient
        .cancelQueries({ queryKey: paperSourceFilesQueryKey(documentId) })
        .then(() => {
          queryClient.removeQueries({ queryKey: paperSourceFilesQueryKey(documentId) });
        });
      void refetch();
    });
  }, [documentId, open, queryClient, refetch]);

  const processingActive = isActiveDocumentStatus(processingStatusCurrent);
  const actionsDisabled = disableActions || actionLoading || isFetching || processingActive;
  const actionsDisabledRef = React.useRef(actionsDisabled);
  actionsDisabledRef.current = actionsDisabled;
  const isDeleteConfirmIneligible = !deleting && (actionsDisabled || !paperDisplayName);

  const handleOpenDeleteConfirm = React.useCallback(() => {
    if (!documentId || !onDelete || actionsDisabled || !paperDisplayName || deleteInFlightRef.current) {
      return;
    }
    deleteConfirmConsumedRef.current = false;
    setActionError(null);
    setDeleteConfirmOpen(true);
  }, [actionsDisabled, documentId, onDelete, paperDisplayName]);

  const handleCancelDelete = React.useCallback(() => {
    if (deleteInFlightRef.current) {
      return;
    }
    deleteConfirmConsumedRef.current = true;
    setDeleteConfirmOpen(false);
  }, []);

  const handleConfirmDelete = React.useCallback(async () => {
    if (
      !open
      || !deleteConfirmOpen
      || deleteConfirmConsumedRef.current
      || !documentId
      || !onDelete
      || deleteInFlightRef.current
      || actionsDisabled
      || actionsDisabledRef.current
      || !paperDisplayName
    ) {
      return;
    }
    deleteConfirmConsumedRef.current = true;
    deleteInFlightRef.current = true;
    setActionError(null);
    setActionLoading(true);
    setDeleting(true);
    try {
      await onDelete(documentId);
      if (onRefreshRequested) {
        await onRefreshRequested();
      }
      setDeleteConfirmOpen(false);
      onClose();
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to delete document';
      setActionError(message);
      setDeleteConfirmOpen(false);
    } finally {
      deleteInFlightRef.current = false;
      setDeleting(false);
      setActionLoading(false);
    }
  }, [actionsDisabled, deleteConfirmOpen, documentId, onClose, onDelete, onRefreshRequested, open, paperDisplayName]);

  const renderInfoItem = (label: string, value: React.ReactNode) => (
    <Box key={label} sx={{ mb: 1.5 }}>
      <Typography variant="caption" sx={{
        color: "text.secondary"
      }}>
        {label}
      </Typography>
      <Typography variant="body1" component="div">{value ?? '—'}</Typography>
    </Box>
  );

  const externalIdsText = React.useMemo(
    () => formatExternalIdsText(sourceProvenance?.externalIds ?? referenceLink?.externalIds),
    [referenceLink?.externalIds, sourceProvenance?.externalIds],
  );

  const accessGroupIdsText = React.useMemo(() => {
    const accessGroupIds = sourceProvenance?.accessGroupIds;
    return accessGroupIds?.length ? accessGroupIds.join(', ') : null;
  }, [sourceProvenance]);

  const importedReferenceText =
    sourceProvenance?.referenceCurie?.trim()
    || sourceProvenance?.referenceId?.trim()
    || null;

  return (
    <>
      <Dialog
        open={open}
        onClose={deleting ? undefined : onClose}
        fullWidth
        maxWidth="md"
        slotProps={{ transition: { onEntered: handleDialogEntered } }}
      >
        <DialogTitle sx={{ pb: 1 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between"
            }}>
            <Typography variant="h6" component="span" sx={{ minWidth: 0, overflowWrap: 'anywhere' }}>
              {documentTitle}
            </Typography>
            <Stack direction="row" spacing={1} sx={{
              alignItems: "center",
              flexShrink: 0,
            }}>
              <Tooltip title="Refresh details">
                <span>
                  <IconButton
                    onClick={handleManualRefresh}
                    size="small"
                    disabled={!documentId || isFetching || deleting}
                    aria-label="refresh details"
                  >
                    <RefreshIcon fontSize="small" />
                  </IconButton>
                </span>
              </Tooltip>
              <IconButton
                onClick={onClose}
                size="small"
                disabled={deleting}
                aria-label="close details dialog"
              >
                <Close fontSize="small" />
              </IconButton>
            </Stack>
          </Box>
        </DialogTitle>
      <DialogContent dividers sx={{ pt: 1, pb: 0 }}>
        {isInitialLoading && (
          <Box sx={{ display: 'flex', justifyContent: 'center', py: 4 }}>
            <CircularProgress size={28} thickness={4} />
          </Box>
        )}

        {fetchErrorMessage && (
          <Alert severity="error" sx={{ mb: 2 }}>
            {fetchErrorMessage}
          </Alert>
        )}

        {details && (
          <Stack spacing={3} sx={{ pt: 1 }}>
            <Stack direction="row" spacing={2} useFlexGap sx={{
              flexWrap: "wrap"
            }}>
              <Chip
                label={`Processing: ${details.document.processingStatus}`}
                color={getStatusColor(details.document.processingStatus)}
                size="small"
              />
              <Chip
                label={`Chunks: ${details.document.chunkCount ?? '—'}`}
                size="small"
                variant="outlined"
              />
            </Stack>

            <Grid container spacing={2}>
              <Grid size={12}>
                <Paper variant="outlined" sx={{ p: 2 }}>
                  <Typography variant="subtitle2" gutterBottom>
                    Document Info
                  </Typography>
                  <Divider sx={{ mb: 2 }} />
                  {renderInfoItem('Filename', details.document.filename)}
                  {renderInfoItem('File Size', formatFileSize(details.document.fileSize))}
                  {renderInfoItem('Created', formatDateTime(details.document.creationDate))}
                </Paper>
              </Grid>
              {documentId && (
                <Grid size={12}>
                  <Box
                    ref={setFilesSectionNode}
                    data-testid="document-details-files-section"
                    tabIndex={-1}
                    sx={{ outline: 'none' }}
                  >
                    <DocumentFilesSection
                      documentId={documentId}
                      documentTitle={details.document.title || details.document.filename}
                      providerLabel={filesProviderLabel}
                      providerShortLabel={filesProviderShortLabel}
                      providerReferenceKey={filesProviderReferenceKey}
                      processingStatus={processingStatusCurrent}
                      open={open}
                      onFilesChanged={handleFilesChanged}
                    />
                  </Box>
                </Grid>
              )}
              <Grid size={12}>
                <Paper variant="outlined" sx={{ p: 2 }} data-testid="document-details-source-section">
                  <Box
                    sx={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 1,
                      mb: 1,
                    }}
                  >
                    <Typography variant="subtitle2">
                      Source
                    </Typography>
                    {open && documentId && (
                      <DocumentReferenceControl
                        key={documentId}
                        actions={referenceActions}
                        disabled={deleting}
                        document={referenceTarget}
                        importEnabled={!isImportedDocument && providerConfigQuery.data?.importEnabled === true}
                        onChanged={handleReferenceChanged}
                        onRetrySource={() => void providerConfigQuery.refetch()}
                        presentation={referenceControlPresentation}
                        sourceCheckFailed={!isImportedDocument && providerConfigQuery.isError}
                        variant="header-action"
                      />
                    )}
                  </Box>
                  <Divider sx={{ mb: 2 }} />
                  {isImportedDocument ? (
                    <Grid container spacing={2}>
                      <Grid
                        size={{
                          xs: 12,
                          md: 6
                        }}>
                        {renderInfoItem('Origin', documentSourceProviderLabel(sourceProvenance))}
                        {renderInfoItem(
                          referenceFieldLabel,
                          importedReferenceText ?? 'Not available'
                        )}
                        {renderInfoItem('External IDs', externalIdsText)}
                        {renderInfoItem('Source MD5', sourceProvenance?.sourceMd5)}
                      </Grid>
                      <Grid
                        size={{
                          xs: 12,
                          md: 6
                        }}>
                        {renderInfoItem('Source File', sourceProvenance?.sourceFileId)}
                        {renderInfoItem('PDF Artifact', sourceProvenance?.pdfArtifactId)}
                        {renderInfoItem('Converted Artifact', sourceProvenance?.convertedArtifactId)}
                        {renderInfoItem(
                          'Converted File',
                          [sourceProvenance?.fileClass, sourceProvenance?.fileExtension]
                            .filter(Boolean)
                            .join(' / ') || null
                        )}
                        {renderInfoItem('Import Status', sourceProvenance?.importStatus ?? sourceProvenance?.artifactStatus)}
                        {renderInfoItem('Access', sourceProvenance?.accessScope)}
                        {accessGroupIdsText && renderInfoItem('Access groups', accessGroupIdsText)}
                        {renderInfoItem('Viewer Mode', sourceProvenance?.viewerMode)}
                      </Grid>
                    </Grid>
                  ) : (
                    <Grid container spacing={2}>
                      <Grid
                        size={{
                          xs: 12,
                          md: 6
                        }}>
                        {renderInfoItem('Origin', 'Uploaded PDF')}
                        {renderInfoItem(
                          referenceFieldLabel,
                          referenceLink ? (
                            <Stack spacing={0.25}>
                              <Typography variant="body1" component="span">
                                {referenceLink.referenceCurie}
                              </Typography>
                              {referenceLink.referenceTitle && (
                                <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                                  {referenceLink.referenceTitle}
                                </Typography>
                              )}
                            </Stack>
                          ) : (
                            'Not linked'
                          )
                        )}
                      </Grid>
                      <Grid
                        size={{
                          xs: 12,
                          md: 6
                        }}>
                        {renderInfoItem('External IDs', externalIdsText)}
                        {referenceLink?.linkedAt && renderInfoItem('Linked', formatDateTime(referenceLink.linkedAt))}
                      </Grid>
                    </Grid>
                  )}
                </Paper>
              </Grid>
            </Grid>

            {details.document.errorMessage && (
              <Alert severity="error">{details.document.errorMessage}</Alert>
            )}

          </Stack>
        )}

        {!isInitialLoading && !details && !fetchErrorMessage && (
          <Typography
            variant="body2"
            sx={{
              color: "text.secondary",
              py: 2
            }}>
            No details available for this document.
          </Typography>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, py: 2 }}>
        {actionError && (
          <Alert severity="error" sx={{ mr: 'auto' }}>
            {actionError}
          </Alert>
        )}
        {onReembed && (
          <Button
            variant="outlined"
            onClick={handleReembed}
            disabled={actionsDisabled}
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
          >
            Re-embed
          </Button>
        )}
        {onDelete && (
          <Button
            variant="outlined"
            color="error"
            onClick={handleOpenDeleteConfirm}
            disabled={actionsDisabled || !paperDisplayName}
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
          >
            Delete
          </Button>
        )}
        <Button onClick={onClose} disabled={actionLoading} sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}>
          Close
        </Button>
      </DialogActions>
      </Dialog>
      <DeleteDocumentDialog
        open={deleteConfirmOpen}
        paperName={paperDisplayName}
        deleting={deleting}
        confirmDisabled={isDeleteConfirmIneligible}
        onCancel={handleCancelDelete}
        onConfirm={() => void handleConfirmDelete()}
      />
    </>
  );
};

export default DocumentDetailsDialog;
