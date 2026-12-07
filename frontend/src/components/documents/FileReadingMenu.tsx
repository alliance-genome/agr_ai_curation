import { useEffect, useId, useMemo, useState, type MouseEvent } from 'react'
import {
  Box,
  Button,
  Checkbox,
  Divider,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import KeyboardArrowDownIcon from '@mui/icons-material/KeyboardArrowDown'
import WarningAmberIcon from '@mui/icons-material/WarningAmber'

import {
  fileDisplayLabel,
  type PendingSupplement,
  type ViewerFile,
} from '@/components/pdfViewer/viewerFiles'
import {
  formatPendingSupplementsCountLabel,
  pendingSupplementName,
  pendingSupplementStateLabel,
} from '@/features/documents/pendingSupplements'

const DEFAULT_MAX_FILENAME_LENGTH = 28

export interface FormatReadingLabelOptions {
  maxFilenameLength?: number
}

export interface SessionReadingPreference {
  sessionId: string | null
  /** The durable session's bound active_document_id, or null if unbound. */
  boundDocumentId?: string | null
  customized: boolean
  documentId: string | null
  fileIds: string[] | null
}

export interface ReadingSaveWaitResult {
  ok: boolean
  error?: string
}

export interface ChatReadingSummary {
  /** Active paper ID, or null when no paper is loaded. */
  documentId: string | null
  /** Ready files for the active paper in canonical tab order. */
  readyFiles: ViewerFile[]
  /** Chosen or uploading supplemental files not readable yet. */
  pendingSupplements?: PendingSupplement[]
  /** Effective selected ready file IDs in canonical tab order. */
  selectedFileIds: string[]
  /** True once the curator customized Reading for this session & paper. */
  customized: boolean
  /** Compact button/summary label (e.g. "All 3 files", "Both files", "Main paper", "Nothing selected"). */
  label: string
  /** Full filenames tooltip text. */
  tooltip: string
  /** True when a paper is loaded and 0 ready files are selected (or explicit customized empty []). */
  isEmptySelection: boolean
  /** True while the paper's file list is loading. */
  isLoadingFiles: boolean
  /** Non-null when fetching the paper's files failed. */
  filesError?: string | null
  /** Drains any in-flight Reading PATCH saves and verifies the final selection is valid. */
  waitForPendingSave?: (
    expectedSessionId: string | null,
    expectedDocumentId: string | null,
  ) => Promise<ReadingSaveWaitResult>
}

export interface FileReadingMenuProps {
  /** Paper files (non-ready files are ignored; keyed strictly by canonical file_id). */
  files: readonly ViewerFile[]
  /** Chosen or uploading supplemental files not readable yet. */
  pendingSupplements?: readonly PendingSupplement[]
  /** Currently ticked canonical file IDs. */
  selectedFileIds: readonly string[]
  /** Called with the updated ordered list of canonical ready file IDs. */
  onChange: (nextSelectedFileIds: string[]) => void
  /** Disable opening and editing the selection (e.g. while streaming). */
  disabled?: boolean
  /** Optional explanation surfaced in the button tooltip while disabled. */
  disabledReason?: string
  /** Accessible name prefix for the trigger button. Defaults to "Reading". */
  ariaLabel?: string
  /** Button size. Defaults to "small". */
  size?: 'small' | 'medium'
  /** Optional maximum character count for compact single-supplement button labels. */
  maxFilenameLength?: number
}

/** Filter paper files to ready files only, preserving canonical order. */
export function getReadyViewerFiles(files: readonly ViewerFile[]): ViewerFile[] {
  return files.filter((file) => file.status === 'ready')
}

/** Resolve ready files and selected ready files in canonical order. */
export function resolveSelectedReadyFiles(
  files: readonly ViewerFile[],
  selectedFileIds: readonly string[],
): { readyFiles: ViewerFile[]; selectedFiles: ViewerFile[] } {
  const readyFiles = getReadyViewerFiles(files)
  const selectedSet = new Set(selectedFileIds)
  const selectedFiles = readyFiles.filter((file) => selectedSet.has(file.file_id))
  return { readyFiles, selectedFiles }
}

/** Truncate a single filename for compact button labels; full filenames stay in tooltips and dropdowns. */
export function truncateReadingFilename(
  filename: string,
  maxLength: number = DEFAULT_MAX_FILENAME_LENGTH,
): string {
  if (filename.length <= maxLength) {
    return filename
  }
  const safeLimit = Math.max(2, maxLength)
  return `${filename.slice(0, safeLimit - 1).trimEnd()}…`
}

/**
 * Compute the compact Reading label for a paper's ready files and selected file IDs:
 * - "Nothing selected" (0 selected)
 * - "Main paper" (only main selected)
 * - truncated filename (1 supplement selected)
 * - "Both files" (2 of 2 ready files selected)
 * - "All N files" (N >= 3 ready files all selected)
 * - "K of N files" (partial subset with K >= 2)
 */
export function formatReadingLabel(
  files: readonly ViewerFile[],
  selectedFileIds: readonly string[],
  options?: FormatReadingLabelOptions,
): string {
  const { readyFiles, selectedFiles } = resolveSelectedReadyFiles(files, selectedFileIds)
  const totalCount = readyFiles.length
  const selectedCount = selectedFiles.length

  if (selectedCount === 0) {
    return 'Nothing selected'
  }

  if (selectedCount === 1) {
    const onlyFile = selectedFiles[0]!
    if (onlyFile.role === 'main') {
      return 'Main paper'
    }
    return truncateReadingFilename(fileDisplayLabel(onlyFile), options?.maxFilenameLength)
  }

  if (selectedCount === totalCount) {
    return totalCount === 2 ? 'Both files' : `All ${totalCount} files`
  }

  return `${selectedCount} of ${totalCount} files`
}

/** Build the full-filename tooltip for the current Reading selection. */
export function formatReadingTooltip(
  files: readonly ViewerFile[],
  selectedFileIds: readonly string[],
  disabledReason?: string,
  pendingSupplements?: readonly PendingSupplement[],
): string {
  const { selectedFiles } = resolveSelectedReadyFiles(files, selectedFileIds)
  const baseText = selectedFiles.length === 0
    ? 'Nothing selected'
    : selectedFiles
        .map((file) => (
          file.role === 'main'
            ? `${fileDisplayLabel(file)} (main paper)`
            : fileDisplayLabel(file)
        ))
        .join(', ')

  const pendingText = pendingSupplements && pendingSupplements.length > 0
    ? `Not ready yet (not read by AI): ${pendingSupplements
        .map((item) => `${pendingSupplementName(item)} (${pendingSupplementStateLabel(item)})`)
        .join(', ')}`
    : null

  return [baseText, pendingText, disabledReason].filter(Boolean).join(' — ')
}

export function FileReadingMenu({
  files,
  pendingSupplements = [],
  selectedFileIds,
  onChange,
  disabled = false,
  disabledReason,
  ariaLabel = 'Reading',
  size = 'small',
  maxFilenameLength,
}: FileReadingMenuProps) {
  const theme = useTheme()
  const menuId = useId()
  const [anchorEl, setAnchorEl] = useState<HTMLElement | null>(null)

  const { readyFiles, selectedFiles } = useMemo(
    () => resolveSelectedReadyFiles(files, selectedFileIds),
    [files, selectedFileIds],
  )
  const selectedSet = useMemo(
    () => new Set(selectedFiles.map((file) => file.file_id)),
    [selectedFiles],
  )
  const compactLabel = useMemo(
    () => formatReadingLabel(readyFiles, selectedFileIds, { maxFilenameLength }),
    [maxFilenameLength, readyFiles, selectedFileIds],
  )
  const tooltipText = useMemo(
    () => formatReadingTooltip(
      readyFiles,
      selectedFileIds,
      disabled ? disabledReason : undefined,
      pendingSupplements,
    ),
    [disabled, disabledReason, pendingSupplements, readyFiles, selectedFileIds],
  )

  const isEmpty = selectedFiles.length === 0
  const hasPendingSupplements = pendingSupplements.length > 0
  const pendingCountLabel = hasPendingSupplements
    ? formatPendingSupplementsCountLabel(pendingSupplements)
    : null
  const showWarningCue = isEmpty || hasPendingSupplements
  const warningTextColor = theme.palette.mode === 'dark'
    ? theme.palette.warning.light
    : theme.palette.warning.dark
  const isButtonDisabled = disabled || readyFiles.length === 0
  const isOpen = Boolean(anchorEl) && !isButtonDisabled

  useEffect(() => {
    if (isButtonDisabled && anchorEl) {
      setAnchorEl(null)
    }
  }, [anchorEl, isButtonDisabled])

  const handleOpen = (event: MouseEvent<HTMLButtonElement>) => {
    if (isButtonDisabled) {
      return
    }
    setAnchorEl(event.currentTarget)
  }

  const handleClose = () => {
    setAnchorEl(null)
  }

  const handleToggleFile = (fileId: string) => {
    if (isButtonDisabled) {
      return
    }
    const nextSelected = new Set(selectedSet)
    if (nextSelected.has(fileId)) {
      nextSelected.delete(fileId)
    } else {
      nextSelected.add(fileId)
    }
    const orderedIds = readyFiles
      .filter((file) => nextSelected.has(file.file_id))
      .map((file) => file.file_id)
    onChange(orderedIds)
  }

  return (
    <>
      <Tooltip title={tooltipText} arrow>
        <Box component="span" sx={{ display: 'inline-flex', maxWidth: '100%' }}>
          <Button
            type="button"
            size={size}
            variant="outlined"
            color={showWarningCue ? 'warning' : 'inherit'}
            disabled={isButtonDisabled}
            onClick={handleOpen}
            aria-label={
              pendingCountLabel
                ? `${ariaLabel}: ${compactLabel}, ${pendingCountLabel}`
                : `${ariaLabel}: ${compactLabel}`
            }
            aria-haspopup="menu"
            aria-expanded={isOpen ? 'true' : undefined}
            aria-controls={isOpen ? menuId : undefined}
            data-reading-empty={isEmpty ? 'true' : 'false'}
            data-reading-pending-count={String(pendingSupplements.length)}
            startIcon={showWarningCue ? <WarningAmberIcon sx={{ fontSize: 16 }} /> : undefined}
            endIcon={<KeyboardArrowDownIcon sx={{ fontSize: 16 }} />}
            sx={{
              textTransform: 'none',
              fontSize: size === 'small' ? '0.8125rem' : '0.875rem',
              fontWeight: isEmpty ? 600 : 500,
              lineHeight: 1.25,
              py: size === 'small' ? 0.25 : 0.5,
              px: 1,
              minHeight: size === 'small' ? 28 : 34,
              '@media (pointer: coarse)': {
                minHeight: 44,
              },
              minWidth: 0,
              maxWidth: '100%',
              whiteSpace: 'nowrap',
              borderColor: showWarningCue
                ? alpha(theme.palette.warning.main, isEmpty ? 1 : 0.55)
                : theme.palette.divider,
              color: isEmpty
                ? warningTextColor
                : theme.palette.text.primary,
              backgroundColor: showWarningCue
                ? alpha(
                    theme.palette.warning.main,
                    isEmpty
                      ? 0.1
                      : (theme.palette.mode === 'dark' ? 0.1 : 0.06),
                  )
                : 'transparent',
              '& .MuiButton-startIcon': {
                mr: 0.5,
                color: warningTextColor,
              },
              '&:hover': {
                borderColor: showWarningCue
                  ? theme.palette.warning.main
                  : theme.palette.text.secondary,
                backgroundColor: showWarningCue
                  ? alpha(theme.palette.warning.main, isEmpty ? 0.16 : 0.14)
                  : theme.palette.action.hover,
              },
              '& .MuiButton-endIcon': {
                ml: 0.5,
              },
            }}
          >
            <Box
              component="span"
              sx={{
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {compactLabel}
            </Box>
            {pendingCountLabel && (
              <Box
                component="span"
                sx={{
                  ml: 0.5,
                  fontSize: '0.75rem',
                  fontWeight: 600,
                  color: warningTextColor,
                  flexShrink: 0,
                }}
              >
                · {pendingCountLabel}
              </Box>
            )}
          </Button>
        </Box>
      </Tooltip>

      <Menu
        id={menuId}
        anchorEl={anchorEl}
        open={isOpen}
        onClose={handleClose}
        slotProps={{
          list: {
            'aria-label': `${ariaLabel} files`,
            dense: true,
          },
          paper: {
            sx: {
              minWidth: 240,
              maxWidth: 440,
            },
          },
        }}
      >
        {readyFiles.map((file) => {
          const fullName = fileDisplayLabel(file)
          const checked = selectedSet.has(file.file_id)
          const roleLabel = file.role === 'main' ? 'Main paper' : 'Supplement'
          return (
            <MenuItem
              key={file.file_id}
              onClick={() => handleToggleFile(file.file_id)}
              sx={{
                alignItems: 'flex-start',
                gap: 0.75,
                py: 0.75,
                px: 1.25,
                whiteSpace: 'normal',
              }}
            >
              <Checkbox
                size="small"
                checked={checked}
                readOnly
                tabIndex={-1}
                slotProps={{ input: { 'aria-label': fullName } }}
                sx={{ p: 0.25, mt: 0.125, flexShrink: 0 }}
              />
              <Box sx={{ minWidth: 0, flex: 1 }}>
                <Typography
                  variant="body2"
                  sx={{
                    overflowWrap: 'anywhere',
                    wordBreak: 'break-word',
                    lineHeight: 1.35,
                  }}
                >
                  {fullName}
                </Typography>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: 'block', lineHeight: 1.2 }}
                >
                  {roleLabel}
                </Typography>
              </Box>
            </MenuItem>
          )
        })}
        {hasPendingSupplements && (
          <Box
            component="li"
            role="presentation"
            data-testid="reading-menu-pending-section"
            sx={{ listStyle: 'none' }}
          >
            <Divider sx={{ my: 0.5 }} />
            <Box
              sx={{
                px: 1.5,
                py: 0.75,
                backgroundColor: alpha(
                  theme.palette.warning.main,
                  theme.palette.mode === 'dark' ? 0.1 : 0.06,
                ),
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, mb: 0.5 }}>
                <WarningAmberIcon sx={{ fontSize: 16, color: warningTextColor, flexShrink: 0 }} />
                <Typography
                  variant="caption"
                  sx={{ fontWeight: 600, color: warningTextColor, lineHeight: 1.3 }}
                >
                  Not ready yet (not read by AI)
                </Typography>
              </Box>
              <Box
                component="ul"
                aria-label="Pending supplements not ready yet"
                sx={{ m: 0, pl: 2, display: 'flex', flexDirection: 'column', gap: 0.375 }}
              >
                {pendingSupplements.map((item, index) => (
                  <Box component="li" key={`${pendingSupplementName(item)}-${item.state}-${index}`}>
                    <Typography
                      variant="caption"
                      sx={{
                        display: 'block',
                        color: 'text.primary',
                        fontWeight: 500,
                        overflowWrap: 'anywhere',
                        lineHeight: 1.3,
                      }}
                    >
                      {pendingSupplementName(item)}
                    </Typography>
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ display: 'block', lineHeight: 1.2 }}
                    >
                      {pendingSupplementStateLabel(item)}
                    </Typography>
                  </Box>
                ))}
              </Box>
            </Box>
          </Box>
        )}
      </Menu>
    </>
  )
}

export default FileReadingMenu
