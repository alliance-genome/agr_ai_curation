import React, { useState, useEffect, useMemo, useRef } from 'react';
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  ListItemButton,
  Typography,
  CircularProgress,
  Alert,
  Box,
} from '@mui/material';
import {
  PictureAsPdf,
  Code,
  DataObject,
  Download,
  Article,
} from '@mui/icons-material';
import { useQuery } from '@tanstack/react-query';
import { fetchPaperFilesForQuery, paperFilesQueryKey } from './DocumentFilesSection';
import {
  LIBRARY_DOWNLOAD_TEXT,
  supplementalFilesDownloadNoticeText,
} from './paperFileReasonText';

interface DocumentDownloadDialogProps {
  open: boolean;
  documentId: string | null;
  onClose: () => void;
  onOpenFilesInDetails?: (documentId: string) => void;
}

interface DownloadableFile {
  type: 'pdf' | 'pdfx_json' | 'processed_json' | 'source_markdown';
  label: string;
  description: string;
  icon: React.ReactNode;
  available: boolean;
  size?: number;
}

const DocumentDownloadDialog: React.FC<DocumentDownloadDialogProps> = ({
  open,
  documentId,
  onClose,
  onOpenFilesInDetails,
}) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [artifactDownloadError, setArtifactDownloadError] = useState<string | null>(null);
  const [downloadableFiles, setDownloadableFiles] = useState<DownloadableFile[]>([]);
  const openGenerationRef = useRef(0);
  const artifactDownloadControllersRef = useRef<Set<AbortController>>(new Set());

  const filesQuery = useQuery({
    queryKey: paperFilesQueryKey(documentId ?? ''),
    queryFn: ({ signal }) => fetchPaperFilesForQuery(documentId!, signal),
    enabled: open && Boolean(documentId),
    retry: false,
    refetchOnWindowFocus: false,
  });

  const readySupplementCount = useMemo(
    () =>
      (filesQuery.data?.files ?? []).filter(
        (file) => file.role === 'supplement' && file.status === 'ready',
      ).length,
    [filesQuery.data?.files],
  );

  useEffect(() => {
    openGenerationRef.current += 1;
    const controllers = artifactDownloadControllersRef.current;
    for (const activeController of controllers) {
      activeController.abort();
    }
    controllers.clear();
    setArtifactDownloadError(null);

    if (!open || !documentId) {
      setLoading(false);
      setError(null);
      setDownloadableFiles([]);
      return;
    }

    const controller = new AbortController();

    const fetchDownloadInfo = async () => {
      setLoading(true);
      setError(null);

      try {
        const response = await fetch(
          `/api/weaviate/documents/${documentId}/download-info`,
          { signal: controller.signal },
        );

        if (!response.ok) {
          throw new Error('Failed to fetch download information');
        }

        const data = await response.json();
        if (controller.signal.aborted) return;

        const viewerMode = typeof data.viewer_mode === 'string' ? data.viewer_mode : null;
        const isTextOnly = viewerMode === 'text';
        // A paper of supplements only has no main file, so none of these downloads exists.
        const hasNoMainFile = data.has_main_file === false;

        const files: DownloadableFile[] = [
          {
            type: 'pdf',
            label: 'Original PDF',
            description: hasNoMainFile
              ? 'This paper has no main file; it holds supplements only'
              : isTextOnly
                ? 'No local PDF is stored for this provider text import'
                : 'The original uploaded PDF document',
            icon: <PictureAsPdf color="error" />,
            available: data.pdf_available || false,
            size: data.pdf_size,
          },
          {
            type: 'pdfx_json',
            label: 'Raw Extraction JSON',
            description: 'Raw output from the PDF extraction service',
            icon: <Code color="primary" />,
            available: data.pdfx_json_available || false,
            size: data.pdfx_json_size,
          },
          {
            type: 'processed_json',
            label: 'Processed JSON',
            description: 'Cleaned and normalized document ready for embedding',
            icon: <DataObject color="success" />,
            available: data.processed_json_available || false,
            size: data.processed_json_size,
          },
          {
            type: 'source_markdown',
            label: 'Source Markdown',
            description: 'Provider-converted Markdown used for ingestion',
            icon: <Article color="secondary" />,
            available: data.source_markdown_available || false,
            size: data.source_markdown_size,
          },
        ];

        setDownloadableFiles(files);
      } catch (err) {
        if (
          controller.signal.aborted
          || (err instanceof Error && err.name === 'AbortError')
        ) {
          return;
        }
        setError(err instanceof Error ? err.message : 'An error occurred');
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    };

    void fetchDownloadInfo();

    return () => {
      controller.abort();
      openGenerationRef.current += 1;
      for (const activeController of controllers) {
        activeController.abort();
      }
      controllers.clear();
    };
  }, [open, documentId]);

  const handleDownload = async (fileType: string) => {
    if (!open || !documentId) return;

    const openGeneration = openGenerationRef.current;
    const controller = new AbortController();
    artifactDownloadControllersRef.current.add(controller);
    setArtifactDownloadError(null);

    try {
      const response = await fetch(
        `/api/weaviate/documents/${documentId}/download/${fileType}`,
        { method: 'GET', credentials: 'same-origin', signal: controller.signal }
      );
      if (controller.signal.aborted || openGenerationRef.current !== openGeneration) {
        return;
      }

      if (!response.ok) {
        throw new Error(`Failed to download ${fileType}`);
      }

      // Get filename from Content-Disposition header or use default
      const contentDisposition = response.headers.get('Content-Disposition');
      let filename = `${documentId}_${fileType}`;

      if (contentDisposition) {
        const filenameMatch = contentDisposition.match(/filename[^;=\n]*=((['"]).*?\2|[^;\n]*)/);
        if (filenameMatch && filenameMatch[1]) {
          filename = filenameMatch[1].replace(/['"]/g, '');
        }
      }

      // Create blob and download
      const blob = await response.blob();
      if (controller.signal.aborted || openGenerationRef.current !== openGeneration) {
        return;
      }
      const url = window.URL.createObjectURL(blob);
      let a: HTMLAnchorElement | null = null;
      try {
        a = document.createElement('a');
        a.style.display = 'none';
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
      } finally {
        a?.remove();
        window.URL.revokeObjectURL(url);
      }
    } catch (err) {
      if (
        controller.signal.aborted
        || openGenerationRef.current !== openGeneration
        || (err instanceof Error && err.name === 'AbortError')
      ) {
        return;
      }
      setArtifactDownloadError(
        `Failed to download ${fileType}: ${err instanceof Error ? err.message : 'Unknown error'}`,
      );
    } finally {
      artifactDownloadControllersRef.current.delete(controller);
    }
  };

  const formatFileSize = (bytes?: number): string => {
    if (bytes === undefined || bytes === null) return '';
    if (bytes === 0) return '0 Bytes';
    const k = 1024;
    const sizes = ['Bytes', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
    >
      <DialogTitle>
        Download Document Files
      </DialogTitle>
      <DialogContent>
        {loading ? (
          <Box sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
            <CircularProgress />
          </Box>
        ) : error ? (
          <Alert severity="error" sx={{ mb: 2 }}>
            {error}
          </Alert>
        ) : (
          <>
            {artifactDownloadError && (
              <Alert
                severity="error"
                onClose={() => setArtifactDownloadError(null)}
                sx={{ mb: 2 }}
              >
                {artifactDownloadError}
              </Alert>
            )}
            <Typography
              variant="body2"
              sx={{
                color: "text.secondary",
                mb: 2
              }}>
              Select files to download. These represent different stages of document processing.
            </Typography>
            <List>
              {downloadableFiles.map((file) => (
                <ListItem key={file.type} disablePadding>
                  <ListItemButton
                    onClick={() => handleDownload(file.type)}
                    disabled={!file.available}
                  >
                    <ListItemIcon>{file.icon}</ListItemIcon>
                    <ListItemText
                      primary={
                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                          <span>{file.label}</span>
                          {file.size && (
                            <Typography
                              variant="caption"
                              sx={{
                                color: "text.secondary"
                              }}
                            >
                              ({formatFileSize(file.size)})
                            </Typography>
                          )}
                          {!file.available && (
                            <Typography
                              variant="caption"
                              color="error"
                            >
                              Not available
                            </Typography>
                          )}
                        </Box>
                      }
                      secondary={file.description}
                    />
                    {file.available && (
                      <ListItemIcon>
                        <Download />
                      </ListItemIcon>
                    )}
                  </ListItemButton>
                </ListItem>
              ))}
            </List>
          </>
        )}
        {readySupplementCount > 0 && (
          <Alert
            severity="info"
            sx={{ mt: 2, alignItems: 'center' }}
            action={
              onOpenFilesInDetails && documentId ? (
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => onOpenFilesInDetails(documentId)}
                  sx={{ whiteSpace: 'nowrap' }}
                >
                  {LIBRARY_DOWNLOAD_TEXT.openFilesInDetailsButton}
                </Button>
              ) : undefined
            }
          >
            {supplementalFilesDownloadNoticeText(readySupplementCount)}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Close</Button>
      </DialogActions>
    </Dialog>
  );
};

export default DocumentDownloadDialog;
