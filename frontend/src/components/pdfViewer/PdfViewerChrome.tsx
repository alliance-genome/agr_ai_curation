import type { ChangeEvent, DragEventHandler, KeyboardEvent, Ref } from 'react'
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  InputAdornment,
  Paper,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import {
  ChevronLeft as ChevronLeftIcon,
  ChevronRight as ChevronRightIcon,
  FitScreen as FitScreenIcon,
  Search as SearchIcon,
  ZoomIn as ZoomInIcon,
  ZoomOut as ZoomOutIcon,
} from '@mui/icons-material'
import UploadProgressDialog from '@/components/weaviate/UploadProgressDialog'
import {
  formatLocatorQualityLabel,
  getNavigationBadgeColor,
  getNavigationBannerSeverity,
  type PdfViewerNavigationResult,
} from './pdfEvidenceNavigation'
import type { ViewerDocument, ViewerStatus } from './pdfViewerTypes'
import type { UploadDialogState } from './usePdfViewerUpload'
import { TextFileView, VIEWER_FILE_PANEL_ID, viewerFileTabId } from './TextFileView'
import type { TextNavigationRequest } from './viewerFileNavigation'
import { isPdfFile, type ViewerFile } from './viewerFiles'
import { MAIN_FILE_UNAVAILABLE_MESSAGE } from './pdfEvents'
import { ViewerFileTabs } from './ViewerFileTabs'

// Screen-reader-only text (MUI visuallyHidden equivalent, kept local to avoid a transitive @mui/utils import).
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
} as const

interface PdfViewerChromeProps {
  activeDocument: ViewerDocument | null
  activeFile: ViewerFile | null
  /** Polite announcement when evidence opened another file's tab. */
  fileAnnouncement: string
  /** Shown instead of the drop zone when the loaded paper has nothing to show yet. */
  idleNotice: string | null
  onSelectFile: (fileId: string) => void
  textNavigation: TextNavigationRequest | null
  onTextNavigationResult: (request: TextNavigationRequest, result: PdfViewerNavigationResult | null) => void
  /** Closes the navigation banner (the result chips and message go with it). */
  onDismissNavigationResult: () => void
  status: ViewerStatus
  error: string | null
  retryKey: number
  viewerSrc: string
  iframeRef: Ref<HTMLIFrameElement>
  navigationResult: PdfViewerNavigationResult | null
  navigationBannerMessage: string | null
  dragActive: boolean
  uploadInFlight: boolean
  dropError: string | null
  uploadDialog: UploadDialogState
  currentPage: number
  zoomLevel: number
  searchQuery: string
  searchCurrent: number | null
  searchTotal: number | null
  searchNotFound: boolean
  variant?: 'default' | 'curation'
  onDragEnter: DragEventHandler<HTMLDivElement>
  onDragOver: DragEventHandler<HTMLDivElement>
  onDragLeave: DragEventHandler<HTMLDivElement>
  onDrop: DragEventHandler<HTMLDivElement>
  onRetry: () => void
  onCloseUploadDialog: () => void
  onPreviousPage: () => void
  onNextPage: () => void
  onZoomOut: () => void
  onZoomIn: () => void
  onZoomAuto: () => void
  onSearchQueryChange: (query: string) => void
  onSearchNext: () => void
  onSearchPrevious: () => void
}

export function PdfViewerChrome({
  activeDocument,
  activeFile,
  fileAnnouncement,
  idleNotice,
  onSelectFile,
  textNavigation,
  onTextNavigationResult,
  onDismissNavigationResult,
  status,
  error,
  retryKey,
  viewerSrc,
  iframeRef,
  navigationResult,
  navigationBannerMessage,
  dragActive,
  uploadInFlight,
  dropError,
  uploadDialog,
  currentPage,
  zoomLevel,
  searchQuery,
  searchCurrent,
  searchTotal,
  searchNotFound,
  variant = 'default',
  onDragEnter,
  onDragOver,
  onDragLeave,
  onDrop,
  onRetry,
  onCloseUploadDialog,
  onPreviousPage,
  onNextPage,
  onZoomOut,
  onZoomIn,
  onZoomAuto,
  onSearchQueryChange,
  onSearchNext,
  onSearchPrevious,
}: PdfViewerChromeProps) {
  const theme = useTheme()
  const isCurationVariant = variant === 'curation'
  const isDarkCuration = isCurationVariant && theme.palette.mode === 'dark'
  const isLightCuration = isCurationVariant && theme.palette.mode === 'light'
  const showsPdf = activeFile !== null && isPdfFile(activeFile)
  const controlsDisabled = !activeDocument || status !== 'ready'
  const searchDisabled = controlsDisabled || searchQuery.trim().length === 0
  const searchMatchLabel = searchNotFound
    ? 'No matches'
    : searchTotal !== null && searchTotal > 0
      ? `${searchCurrent ?? 0} / ${searchTotal}`
      : ''
  const handleSearchChange = (event: ChangeEvent<HTMLInputElement>) => {
    onSearchQueryChange(event.target.value)
  }
  const handleSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'Enter' && !searchDisabled) {
      event.preventDefault()
      if (event.shiftKey) {
        onSearchPrevious()
      } else {
        onSearchNext()
      }
    }
  }

  return (
    <Paper
      elevation={isCurationVariant ? 0 : 3}
      onDragEnter={!activeDocument ? onDragEnter : undefined}
      onDragOver={!activeDocument ? onDragOver : undefined}
      onDragLeave={!activeDocument ? onDragLeave : undefined}
      onDrop={!activeDocument ? onDrop : undefined}
      sx={{
        height: '100%',
        minWidth: 0,
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
        borderRadius: isCurationVariant ? 1.5 : undefined,
        border: isDarkCuration
          ? `1px solid ${alpha(theme.palette.primary.light, 0.2)}`
          : isLightCuration
            ? `1px solid ${theme.palette.divider}`
            : undefined,
        backgroundColor: isDarkCuration
          ? '#071524'
          : 'background.paper',
        boxShadow: isDarkCuration
          ? `inset 0 1px 0 ${alpha(theme.palette.common.white, 0.05)}, 0 18px 40px ${alpha('#000', 0.24)}`
          : isLightCuration
            ? 'none'
            : undefined,
      }}
    >
      <Box
        sx={{
          px: isCurationVariant ? 1.5 : 2,
          py: isCurationVariant ? 1 : 2,
          minWidth: 0,
          borderBottom: 1,
          borderColor: isDarkCuration ? alpha(theme.palette.primary.light, 0.16) : 'divider',
          background: isDarkCuration
            ? `linear-gradient(180deg, ${alpha(theme.palette.primary.main, 0.08)}, ${alpha('#071524', 0)})`
            : isLightCuration
              ? alpha(theme.palette.background.default, 0.7)
              : undefined,
        }}
      >
        {activeDocument ? (
          <Stack spacing={isCurationVariant ? 1 : 0.5}>
            {isCurationVariant ? (
              <Typography
                variant="subtitle2"
                sx={{
                  color: isDarkCuration ? alpha(theme.palette.common.white, 0.92) : 'text.primary',
                  fontSize: '0.8125rem',
                  fontWeight: 600,
                  letterSpacing: 0,
                  lineHeight: 1.25,
                }}
              >
                Document viewer
              </Typography>
            ) : null}
            <ViewerFileTabs
              files={activeDocument.files}
              activeFileId={activeDocument.activeFileId}
              onSelectFile={onSelectFile}
            />
            {activeDocument.mainFileUnavailable ? (
              <Alert severity="info" variant="outlined" sx={{ py: 0 }}>
                {MAIN_FILE_UNAVAILABLE_MESSAGE}
              </Alert>
            ) : null}
            {navigationResult && (
              <>
                <Stack direction="row" spacing={1} sx={{ flexWrap: 'wrap' }}>
                  <Chip
                    size="small"
                    color={getNavigationBadgeColor(navigationResult)}
                    label={navigationResult.chipLabel ?? formatLocatorQualityLabel(navigationResult.locatorQuality)}
                    sx={{
                      marginTop: 0.5,
                      ...(isCurationVariant && {
                        height: 24,
                        borderRadius: 999,
                        fontWeight: 600,
                        '& .MuiChip-label': { px: 1 },
                      }),
                    }}
                  />
                  <Chip
                    size="small"
                    variant="outlined"
                    label={navigationResult.mode === 'hover' ? 'Hover sync' : 'Selection sync'}
                    sx={{
                      marginTop: 0.5,
                      ...(isCurationVariant && {
                        height: 24,
                        borderColor: isDarkCuration
                          ? alpha(theme.palette.primary.main, 0.54)
                          : alpha(theme.palette.primary.main, 0.4),
                        color: isDarkCuration ? theme.palette.primary.light : theme.palette.primary.main,
                        fontWeight: 600,
                        '& .MuiChip-label': { px: 1 },
                      }),
                    }}
                  />
                  {navigationResult.matchedPage !== null && (
                    <Chip
                      size="small"
                      variant="outlined"
                      label={`Page ${navigationResult.matchedPage}`}
                      sx={{
                        marginTop: 0.5,
                        ...(isCurationVariant && {
                          height: 24,
                          borderColor: isDarkCuration
                            ? alpha(theme.palette.common.white, 0.18)
                            : theme.palette.divider,
                          color: isDarkCuration
                            ? alpha(theme.palette.common.white, 0.78)
                            : theme.palette.text.secondary,
                          fontWeight: 600,
                          '& .MuiChip-label': { px: 1 },
                        }),
                      }}
                    />
                  )}
                </Stack>
                <Typography
                  variant="body2"
                  color={navigationResult.degraded ? 'warning.main' : 'text.secondary'}
                >
                  {navigationBannerMessage}
                </Typography>
              </>
            )}
            {showsPdf ? (
            <Box
              sx={{
                pt: isCurationVariant ? 0 : 0.75,
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                gap: 1,
                minWidth: 0,
                '& .MuiIconButton-root': isDarkCuration
                  ? {
                      border: `1px solid ${alpha(theme.palette.common.white, 0.1)}`,
                      borderRadius: 1,
                      color: alpha(theme.palette.common.white, 0.82),
                      height: 30,
                      width: 30,
                      '&:hover': {
                        backgroundColor: alpha(theme.palette.primary.main, 0.14),
                        borderColor: alpha(theme.palette.primary.main, 0.42),
                      },
                    }
                  : isLightCuration
                    ? {
                        border: `1px solid ${theme.palette.divider}`,
                        borderRadius: 1,
                        color: theme.palette.text.primary,
                        height: 30,
                        width: 30,
                        '&:hover': {
                          backgroundColor: theme.palette.action.hover,
                          borderColor: alpha(theme.palette.primary.main, 0.42),
                        },
                      }
                    : undefined,
              }}
            >
              <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', flex: '0 0 auto', minWidth: 0 }}>
                <Tooltip title="Previous page">
                  <span>
                    <IconButton
                      aria-label="Previous PDF page"
                      size="small"
                      disabled={controlsDisabled || currentPage <= 1}
                      onClick={onPreviousPage}
                    >
                      <ChevronLeftIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
                <Typography
                  variant="body2"
                  sx={{
                    color: 'text.secondary',
                    minWidth: 72,
                    textAlign: 'center',
                    ...(isCurationVariant && {
                      color: isDarkCuration ? alpha(theme.palette.common.white, 0.82) : 'text.primary',
                      fontVariantNumeric: 'tabular-nums',
                      fontWeight: 500,
                      fontSize: '0.75rem',
                    }),
                  }}>
                  {currentPage} / {activeFile?.page_count}
                </Typography>
                <Tooltip title="Next page">
                  <span>
                    <IconButton
                      aria-label="Next PDF page"
                      size="small"
                      disabled={controlsDisabled || currentPage >= (activeFile?.page_count ?? 0)}
                      onClick={onNextPage}
                    >
                      <ChevronRightIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </Stack>
              <Divider orientation="vertical" flexItem sx={{ display: { xs: 'none', sm: 'block' } }} />
              <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', flex: '0 0 auto', minWidth: 0 }}>
                <Tooltip title="Zoom out">
                  <span>
                    <IconButton
                      aria-label="Zoom out"
                      size="small"
                      disabled={controlsDisabled || zoomLevel <= 10}
                      onClick={onZoomOut}
                    >
                      <ZoomOutIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
                <Typography
                  variant="body2"
                  sx={{
                    color: 'text.secondary',
                    minWidth: 48,
                    textAlign: 'center',
                    ...(isCurationVariant && {
                      color: isDarkCuration ? alpha(theme.palette.common.white, 0.82) : 'text.primary',
                      fontVariantNumeric: 'tabular-nums',
                      fontWeight: 500,
                      fontSize: '0.75rem',
                    }),
                  }}>
                  {zoomLevel}%
                </Typography>
                <Tooltip title="Zoom in">
                  <span>
                    <IconButton
                      aria-label="Zoom in"
                      size="small"
                      disabled={controlsDisabled || zoomLevel >= 500}
                      onClick={onZoomIn}
                    >
                      <ZoomInIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
                <Tooltip title="Automatic zoom">
                  <span>
                    <IconButton
                      aria-label="Automatic zoom"
                      size="small"
                      disabled={controlsDisabled}
                      onClick={onZoomAuto}
                    >
                      <FitScreenIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </Stack>
              <TextField
                size="small"
                value={searchQuery}
                onChange={handleSearchChange}
                onKeyDown={handleSearchKeyDown}
                disabled={controlsDisabled}
                placeholder="Find in PDF"
                sx={{
                  flex: '1 1 12rem',
                  minWidth: 0,
                  maxWidth: '100%',
                  '& .MuiInputBase-root': {
                    minWidth: 0,
                  },
                  '& .MuiInputBase-input': {
                    minWidth: 0,
                  },
                  ...(isDarkCuration && {
                    '& .MuiOutlinedInput-root': {
                      backgroundColor: alpha('#020915', 0.58),
                      borderRadius: 1,
                      color: alpha(theme.palette.common.white, 0.88),
                      '& fieldset': {
                        borderColor: alpha(theme.palette.common.white, 0.13),
                      },
                      '&:hover fieldset': {
                        borderColor: alpha(theme.palette.primary.light, 0.38),
                      },
                      '&.Mui-focused fieldset': {
                        borderColor: theme.palette.primary.main,
                      },
                    },
                    '& .MuiInputBase-input': {
                      fontSize: '0.75rem',
                    },
                  }),
                  ...(isLightCuration && {
                    '& .MuiOutlinedInput-root': {
                      backgroundColor: theme.palette.background.paper,
                      borderRadius: 1,
                      color: theme.palette.text.primary,
                      '& fieldset': {
                        borderColor: theme.palette.divider,
                      },
                      '&:hover fieldset': {
                        borderColor: alpha(theme.palette.primary.main, 0.45),
                      },
                      '&.Mui-focused fieldset': {
                        borderColor: theme.palette.primary.main,
                      },
                    },
                    '& .MuiInputBase-input': {
                      fontSize: '0.75rem',
                    },
                  }),
                }}
                slotProps={{
                  input: {
                    startAdornment: (
                      <InputAdornment position="start">
                        <SearchIcon fontSize="small" color="action" />
                      </InputAdornment>
                    ),
                    endAdornment: searchMatchLabel ? (
                      <InputAdornment position="end">
                        <Typography
                          variant="caption"
                          color={searchNotFound ? 'error.main' : 'text.secondary'}
                          sx={{ whiteSpace: 'nowrap' }}
                        >
                          {searchMatchLabel}
                        </Typography>
                      </InputAdornment>
                    ) : undefined,
                  },

                  htmlInput: { 'aria-label': 'Find in PDF' }
                }} />
              <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', flex: '0 0 auto', minWidth: 0 }}>
                <Tooltip title="Previous match">
                  <span>
                    <IconButton
                      aria-label="Previous PDF search match"
                      size="small"
                      disabled={searchDisabled}
                      onClick={onSearchPrevious}
                    >
                      <ChevronLeftIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
                <Tooltip title="Next match">
                  <span>
                    <IconButton
                      aria-label="Next PDF search match"
                      size="small"
                      disabled={searchDisabled}
                      onClick={onSearchNext}
                    >
                      <ChevronRightIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </Stack>
            </Box>
            ) : null}
          </Stack>
        ) : (
          <Typography variant="h6">No document loaded</Typography>
        )}
        <Box
          role="status"
          aria-live="polite"
          data-testid="viewer-file-announcement"
          sx={VISUALLY_HIDDEN_SX}
        >
          {fileAnnouncement}
        </Box>
      </Box>

      <Box
        sx={{
          flex: 1,
          position: 'relative',
          minHeight: 0,
          minWidth: 0,
          backgroundColor: isDarkCuration
            ? '#030a13'
            : isLightCuration
              ? '#eef3f8'
              : undefined,
        }}
      >
        {activeDocument && navigationResult?.degraded && navigationBannerMessage && (
          <Box
            sx={{
              position: 'absolute',
              top: 12,
              left: 12,
              right: 12,
              zIndex: 3,
            }}
          >
            <Alert
              severity={getNavigationBannerSeverity(navigationResult)}
              variant="filled"
              onClose={onDismissNavigationResult}
            >
              {navigationBannerMessage}
            </Alert>
          </Box>
        )}

        {!activeDocument && idleNotice && (
          <Box sx={{ position: 'absolute', inset: 0, zIndex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', p: 3 }}>
            <Alert severity="info" sx={{ maxWidth: 640 }}>
              {idleNotice}
            </Alert>
          </Box>
        )}

        {!activeDocument && !idleNotice && (
          <Box
            role="region"
            aria-label="PDF drop zone"
            sx={{
              position: 'absolute',
              inset: 0,
              zIndex: 1,
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              justifyContent: 'center',
              color: 'text.secondary',
              textAlign: 'center',
              px: 3,
              border: '2px dashed',
              borderColor: dragActive ? 'primary.main' : 'divider',
              backgroundColor: dragActive ? 'action.hover' : 'transparent',
              transition: 'border-color 120ms ease, background-color 120ms ease',
            }}
          >
            <Typography variant="body1" sx={{ mb: 2 }}>
              {dragActive ? 'Drop PDF to upload and load for chat' : 'Drag and drop a PDF here to upload'}
            </Typography>
            {uploadInFlight && (
              <Stack direction="row" spacing={1} sx={{ alignItems: 'center', mb: 2 }}>
                <CircularProgress size={16} />
                <Typography variant="body2" sx={{
                  color: "text.secondary"
                }}>
                  Upload in progress...
                </Typography>
              </Stack>
            )}
            {error && (
              <Alert severity="error" sx={{ mb: 2, maxWidth: 640 }}>
                {error}
              </Alert>
            )}
            {dropError && (
              <Alert severity="error" sx={{ mb: 2, maxWidth: 640 }}>
                {dropError}
              </Alert>
            )}
            <Typography variant="body2" component="div">
              <ul style={{ textAlign: 'left', margin: 0, paddingLeft: '1.5rem' }}>
                <li style={{ marginBottom: '0.75rem' }}>
                  Drop a PDF here to upload and load it for chat.
                </li>
                <li style={{ marginBottom: '0.75rem' }}>
                  For one or multiple uploads, open <strong>Documents</strong> in the top navigation bar,
                  then select <strong>Add Literature</strong> and use Upload PDFs.
                </li>
                <li>To load a PDF you already uploaded, open <strong>Documents</strong>, choose Library, and click the green file icon in that row.</li>
              </ul>
            </Typography>
          </Box>
        )}

        {activeDocument && showsPdf && status === 'loading' && (
          <Box
            sx={{
              position: 'absolute',
              inset: 0,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              backgroundColor: alpha(theme.palette.background.default, theme.palette.mode === 'dark' ? 0.72 : 0.64),
              color: theme.palette.text.primary,
              zIndex: 1,
            }}
          >
            <Stack spacing={2} sx={{ alignItems: 'center' }}>
              <CircularProgress color="inherit" size={48} />
              <Typography variant="body2" sx={{
                color: "inherit"
              }}>
                Loading PDF...
              </Typography>
            </Stack>
          </Box>
        )}

        {activeDocument && status === 'error' && (
          <Box
            sx={{
              position: 'absolute',
              inset: 0,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              backgroundColor: alpha(theme.palette.background.default, 0.92),
              zIndex: 2,
              padding: 3,
            }}
          >
            <Alert
              severity="error"
              sx={{ width: '100%' }}
              action={(
                <Button
                  color="inherit"
                  size="small"
                  onClick={onRetry}
                >
                  Try again
                </Button>
              )}
            >
              {error ?? 'Something went wrong while loading the PDF viewer.'}
            </Alert>
          </Box>
        )}

        {activeDocument && activeFile && !showsPdf ? (
          <TextFileView
            documentId={activeDocument.documentId}
            file={activeFile}
            navigation={textNavigation}
            onNavigationResult={onTextNavigationResult}
          />
        ) : null}

        <iframe
          key={`${activeDocument?.documentId}::${activeDocument?.activeFileId}::${retryKey}`}
          ref={iframeRef}
          title="PDF Viewer"
          src={viewerSrc}
          {...(showsPdf && activeFile
            ? { role: 'tabpanel', id: VIEWER_FILE_PANEL_ID, 'aria-labelledby': viewerFileTabId(activeFile.file_id) }
            : {})}
          style={{
            border: 'none',
            display: showsPdf || !activeDocument ? 'block' : 'none',
            // The blank frame must never intercept drops intended for the uploader.
            pointerEvents: activeDocument ? 'auto' : 'none',
            width: '100%',
            height: '100%',
            backgroundColor: isDarkCuration
              ? '#030a13'
              : isLightCuration
                ? '#eef3f8'
                : theme.palette.background.default,
          }}
        />
      </Box>
      <UploadProgressDialog
        open={uploadDialog.open}
        fileName={uploadDialog.fileName}
        stage={uploadDialog.stage}
        progress={uploadDialog.progress}
        message={uploadDialog.message}
        documentId={uploadDialog.documentId}
        onClose={onCloseUploadDialog}
      />
    </Paper>
  );
}
