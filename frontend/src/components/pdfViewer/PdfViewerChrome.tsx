import type { ChangeEvent, DragEventHandler, KeyboardEvent, Ref } from 'react'
import {
  Alert,
  Box,
  Button,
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
  evidencePassageIndex?: number | null
  evidencePassageCount?: number | null
  onPreviousEvidencePassage?: () => void
  onNextEvidencePassage?: () => void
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
  evidencePassageIndex = null,
  evidencePassageCount = null,
  onPreviousEvidencePassage,
  onNextEvidencePassage,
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
  const isDarkMode = theme.palette.mode === 'dark'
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

  const toolbarIconButtonSx = {
    width: 28,
    height: 28,
    p: 0,
    flexShrink: 0,
    borderRadius: '6px',
    border: `1px solid ${theme.palette.divider}`,
    backgroundColor: isDarkMode
      ? alpha(theme.palette.common.white, 0.04)
      : theme.palette.background.paper,
    color: theme.palette.text.primary,
    '&:hover': {
      backgroundColor: theme.palette.action.hover,
      borderColor: alpha(theme.palette.primary.main, 0.45),
    },
    '&.Mui-disabled': {
      borderColor: theme.palette.divider,
      backgroundColor: 'transparent',
      color: theme.palette.action.disabled,
    },
    '@media (hover: none)': {
      width: 44,
      height: 44,
    },
  } as const

  const statusTone = navigationResult ? getNavigationBadgeColor(navigationResult) : null
  const statusPalette = statusTone ? theme.palette[statusTone] : null
  const statusLabel = navigationResult
    ? (navigationResult.chipLabel ?? formatLocatorQualityLabel(navigationResult.locatorQuality))
    : null
  const statusPageText = navigationResult && navigationResult.matchedPage !== null
    ? `p.${navigationResult.matchedPage}`
    : null
  const statusSummary = statusLabel
    ? (statusPageText ? `${statusLabel} · ${statusPageText}` : statusLabel)
    : ''
  const statusTooltip = navigationBannerMessage?.trim() ?? ''
  const statusAriaLabel = statusTooltip && statusTooltip !== statusSummary
    ? `${statusSummary}. ${statusTooltip}`
    : statusSummary
  const showPassageControls = (
    evidencePassageCount !== null
    && evidencePassageCount > 1
    && evidencePassageIndex !== null
    && Boolean(onPreviousEvidencePassage)
    && Boolean(onNextEvidencePassage)
  )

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
        border: isCurationVariant ? `1px solid ${theme.palette.divider}` : undefined,
        backgroundColor: theme.palette.background.paper,
        boxShadow: isCurationVariant ? 'none' : undefined,
      }}
    >
      <Box
        data-testid="pdf-viewer-chrome-header"
        sx={{
          minWidth: 0,
          flexShrink: 0,
          backgroundColor: theme.palette.background.paper,
        }}
      >
        {activeDocument ? (
          <>
            {/* Row 1 (44px): File tabs + single compact evidence status pill */}
            <Box
              data-testid="pdf-viewer-header-row"
              sx={{
                minHeight: 44,
                px: 1.25,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 1,
                minWidth: 0,
                borderBottom: 1,
                borderColor: 'divider',
              }}
            >
              <ViewerFileTabs
                files={activeDocument.files}
                activeFileId={activeDocument.activeFileId}
                onSelectFile={onSelectFile}
              />
              {navigationResult && statusPalette && statusLabel ? (
                <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', flexShrink: 0 }}>
                  {showPassageControls ? (
                    <Box
                      role="group"
                      aria-label="Evidence passages"
                      data-testid="pdf-evidence-passage-controls"
                      sx={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 0.25,
                        minHeight: 24,
                        px: 0.375,
                        borderRadius: 999,
                        border: `1px solid ${theme.palette.divider}`,
                        backgroundColor: isDarkMode
                          ? alpha(theme.palette.common.white, 0.04)
                          : theme.palette.background.paper,
                        flexShrink: 0,
                      }}
                    >
                      <Tooltip title="Previous passage">
                        <IconButton
                          aria-label="Previous evidence passage"
                          size="small"
                          onClick={onPreviousEvidencePassage}
                          sx={{
                            width: 20,
                            height: 20,
                            p: 0,
                            color: theme.palette.text.primary,
                            '&:hover': { backgroundColor: theme.palette.action.hover },
                            '&:focus-visible': {
                              outline: `2px solid ${theme.palette.primary.main}`,
                              outlineOffset: '1px',
                            },
                            '@media (hover: none)': {
                              width: 44,
                              height: 44,
                            },
                          }}
                        >
                          <ChevronLeftIcon sx={{ fontSize: 15 }} />
                        </IconButton>
                      </Tooltip>
                      <Typography
                        component="span"
                        data-testid="pdf-evidence-passage-counter"
                        sx={{
                          fontSize: '0.6875rem',
                          fontWeight: 600,
                          fontVariantNumeric: 'tabular-nums',
                          color: 'text.primary',
                          px: 0.25,
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {evidencePassageIndex} / {evidencePassageCount}
                      </Typography>
                      <Tooltip title="Next passage">
                        <IconButton
                          aria-label="Next evidence passage"
                          size="small"
                          onClick={onNextEvidencePassage}
                          sx={{
                            width: 20,
                            height: 20,
                            p: 0,
                            color: theme.palette.text.primary,
                            '&:hover': { backgroundColor: theme.palette.action.hover },
                            '&:focus-visible': {
                              outline: `2px solid ${theme.palette.primary.main}`,
                              outlineOffset: '1px',
                            },
                            '@media (hover: none)': {
                              width: 44,
                              height: 44,
                            },
                          }}
                        >
                          <ChevronRightIcon sx={{ fontSize: 15 }} />
                        </IconButton>
                      </Tooltip>
                    </Box>
                  ) : null}
                  <Tooltip
                    arrow
                    describeChild
                    placement="bottom-end"
                    title={statusTooltip}
                  >
                    <Box
                      aria-label={statusAriaLabel}
                      data-status-tone={statusTone ?? undefined}
                      data-testid="pdf-evidence-status-pill"
                      role="status"
                      tabIndex={0}
                      sx={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 0.5,
                        height: 24,
                        px: 1,
                        borderRadius: 999,
                        border: `1px solid ${alpha(statusPalette.main, 0.3)}`,
                        backgroundColor: alpha(statusPalette.main, isDarkMode ? 0.14 : 0.1),
                        color: isDarkMode ? statusPalette.light : statusPalette.dark,
                        fontSize: '0.6875rem',
                        fontWeight: 500,
                        lineHeight: 1.2,
                        whiteSpace: 'nowrap',
                        cursor: 'default',
                        flexShrink: 0,
                        '&:focus-visible': {
                          outline: `2px solid ${theme.palette.primary.main}`,
                          outlineOffset: 2,
                        },
                      }}
                    >
                      <Box
                        aria-hidden
                        component="span"
                        sx={{
                          width: 6,
                          height: 6,
                          borderRadius: '50%',
                          backgroundColor: statusPalette.main,
                          flexShrink: 0,
                        }}
                      />
                      <span>{statusLabel}</span>
                      {statusPageText ? (
                        <>
                          {' '}
                          <Box aria-hidden component="span" sx={{ opacity: 0.55 }}>
                            ·
                          </Box>
                          {' '}
                          <Box component="span" sx={{ fontVariantNumeric: 'tabular-nums' }}>
                            {statusPageText}
                          </Box>
                        </>
                      ) : null}
                    </Box>
                  </Tooltip>
                </Stack>
              ) : null}
            </Box>

            {activeDocument.mainFileUnavailable ? (
              <Box sx={{ px: 1.25, py: 0.5, borderBottom: 1, borderColor: 'divider' }}>
                <Alert severity="info" variant="outlined" sx={{ py: 0 }}>
                  {MAIN_FILE_UNAVAILABLE_MESSAGE}
                </Alert>
              </Box>
            ) : null}

            {/* Row 2 (36px): Compact page navigation, zoom controls, and Find in PDF */}
            {showsPdf ? (
              <Box
                data-testid="pdf-viewer-controls-row"
                sx={{
                  minHeight: 36,
                  px: 1.25,
                  py: 0.5,
                  display: 'flex',
                  flexWrap: 'wrap',
                  alignItems: 'center',
                  gap: 0.75,
                  minWidth: 0,
                  borderBottom: 1,
                  borderColor: 'divider',
                  backgroundColor: isDarkMode
                    ? alpha(theme.palette.background.default, 0.45)
                    : alpha(theme.palette.background.default, 0.75),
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
                        sx={toolbarIconButtonSx}
                      >
                        <ChevronLeftIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </span>
                  </Tooltip>
                  <Typography
                    variant="body2"
                    sx={{
                      color: 'text.primary',
                      minWidth: 52,
                      textAlign: 'center',
                      fontVariantNumeric: 'tabular-nums',
                      fontWeight: 500,
                      fontSize: '0.75rem',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {currentPage} / {activeFile?.page_count}
                  </Typography>
                  <Tooltip title="Next page">
                    <span>
                      <IconButton
                        aria-label="Next PDF page"
                        size="small"
                        disabled={controlsDisabled || currentPage >= (activeFile?.page_count ?? 0)}
                        onClick={onNextPage}
                        sx={toolbarIconButtonSx}
                      >
                        <ChevronRightIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </span>
                  </Tooltip>
                </Stack>
                <Divider orientation="vertical" flexItem sx={{ my: 0.5, display: { xs: 'none', sm: 'block' } }} />
                <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', flex: '0 0 auto', minWidth: 0 }}>
                  <Tooltip title="Zoom out">
                    <span>
                      <IconButton
                        aria-label="Zoom out"
                        size="small"
                        disabled={controlsDisabled || zoomLevel <= 10}
                        onClick={onZoomOut}
                        sx={toolbarIconButtonSx}
                      >
                        <ZoomOutIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </span>
                  </Tooltip>
                  <Typography
                    variant="body2"
                    sx={{
                      color: 'text.primary',
                      minWidth: 42,
                      textAlign: 'center',
                      fontVariantNumeric: 'tabular-nums',
                      fontWeight: 500,
                      fontSize: '0.75rem',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {zoomLevel}%
                  </Typography>
                  <Tooltip title="Zoom in">
                    <span>
                      <IconButton
                        aria-label="Zoom in"
                        size="small"
                        disabled={controlsDisabled || zoomLevel >= 500}
                        onClick={onZoomIn}
                        sx={toolbarIconButtonSx}
                      >
                        <ZoomInIcon sx={{ fontSize: 16 }} />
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
                        sx={toolbarIconButtonSx}
                      >
                        <FitScreenIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </span>
                  </Tooltip>
                </Stack>
                <Divider orientation="vertical" flexItem sx={{ my: 0.5, display: { xs: 'none', sm: 'block' } }} />
                <TextField
                  size="small"
                  value={searchQuery}
                  onChange={handleSearchChange}
                  onKeyDown={handleSearchKeyDown}
                  disabled={controlsDisabled}
                  placeholder="Find in PDF"
                  sx={{
                    flex: '1 1 9rem',
                    minWidth: 112,
                    maxWidth: '100%',
                    '& .MuiOutlinedInput-root': {
                      height: 28,
                      minWidth: 0,
                      borderRadius: '6px',
                      backgroundColor: isDarkMode
                        ? alpha(theme.palette.background.default, 0.72)
                        : theme.palette.background.paper,
                      color: theme.palette.text.primary,
                      pl: 0.75,
                      pr: searchMatchLabel ? 0.75 : 0.5,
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
                      minWidth: 0,
                      py: 0,
                      fontSize: '0.75rem',
                      lineHeight: 1.2,
                    },
                  }}
                  slotProps={{
                    input: {
                      startAdornment: (
                        <InputAdornment position="start" sx={{ mr: 0.5 }}>
                          <SearchIcon sx={{ fontSize: 16, color: 'text.secondary' }} />
                        </InputAdornment>
                      ),
                      endAdornment: searchMatchLabel ? (
                        <InputAdornment position="end" sx={{ ml: 0.5 }}>
                          <Typography
                            variant="caption"
                            color={searchNotFound ? 'error.main' : 'text.secondary'}
                            sx={{
                              whiteSpace: 'nowrap',
                              fontSize: '0.6875rem',
                              fontVariantNumeric: 'tabular-nums',
                            }}
                          >
                            {searchMatchLabel}
                          </Typography>
                        </InputAdornment>
                      ) : undefined,
                    },
                    htmlInput: { 'aria-label': 'Find in PDF' },
                  }}
                />
                <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', flex: '0 0 auto', minWidth: 0 }}>
                  <Tooltip title="Previous match">
                    <span>
                      <IconButton
                        aria-label="Previous PDF search match"
                        size="small"
                        disabled={searchDisabled}
                        onClick={onSearchPrevious}
                        sx={toolbarIconButtonSx}
                      >
                        <ChevronLeftIcon sx={{ fontSize: 16 }} />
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
                        sx={toolbarIconButtonSx}
                      >
                        <ChevronRightIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </span>
                  </Tooltip>
                </Stack>
              </Box>
            ) : null}
          </>
        ) : (
          <Box
            data-testid="pdf-viewer-header-row"
            sx={{
              minHeight: 44,
              px: 1.5,
              display: 'flex',
              alignItems: 'center',
              borderBottom: 1,
              borderColor: 'divider',
            }}
          >
            <Typography
              variant="subtitle2"
              sx={{
                color: 'text.secondary',
                fontSize: '0.875rem',
                fontWeight: 500,
                lineHeight: 1.25,
              }}
            >
              No document loaded
            </Typography>
          </Box>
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
          backgroundColor: theme.palette.background.default,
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
            backgroundColor: theme.palette.background.default,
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
