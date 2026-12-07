import { useId, useState } from 'react'

import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import ContentCopyRoundedIcon from '@mui/icons-material/ContentCopyRounded'
import FactCheckOutlinedIcon from '@mui/icons-material/FactCheckOutlined'
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined'
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded'
import {
  Alert,
  Box,
  Button,
  Divider,
  IconButton,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, type SxProps, type Theme } from '@mui/material/styles'

import FileReadingMenu from '@/components/documents/FileReadingMenu'
import type { PendingSupplement, ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { MONO_FONT_FAMILY } from '@/theme'

import type { ActiveDocument, ConversationStatus } from './types'

export interface ChatHeaderReadingControl {
  readyFiles: readonly ViewerFile[]
  pendingSupplements?: readonly PendingSupplement[]
  selectedFileIds: readonly string[]
  isLoadingFiles: boolean
  filesError: string | null
  saveError: string | null
  disabled: boolean
  disabledReason?: string
  onChange: (nextSelectedFileIds: string[]) => void
  onRetryLoadFiles: () => void
}

interface ChatHeaderProps {
  activeDocument: ActiveDocument | null
  reading?: ChatHeaderReadingControl | null
  conversationStatus: ConversationStatus | null
  normalizedSessionId: string | null
  sessionIdCopied: boolean
  isResetting: boolean
  isUnloadingPDF: boolean
  prepButtonDisabled: boolean
  prepButtonLabel: string
  onCopySessionId: () => void
  onResetConversation: () => void
  onUnloadPDF: () => void
  onOpenPrepDialog: () => void
}

const quietHeaderIconButtonSx: SxProps<Theme> = (theme) => ({
  width: 30,
  height: 30,
  borderRadius: '6px',
  color: theme.palette.text.secondary,
  flexShrink: 0,
  '&:hover': {
    color: theme.palette.text.primary,
    backgroundColor: theme.palette.action.hover,
  },
  '&:focus-visible': {
    outline: `2px solid ${theme.palette.primary.main}`,
    outlineOffset: 2,
  },
  '@media (hover: none)': {
    width: 44,
    height: 44,
  },
})

const resetHeaderIconButtonSx: SxProps<Theme> = (theme) => ({
  width: 30,
  height: 30,
  borderRadius: '6px',
  color: theme.palette.text.secondary,
  flexShrink: 0,
  '&:hover': {
    color: theme.palette.error.main,
    backgroundColor: alpha(
      theme.palette.error.main,
      theme.palette.mode === 'dark' ? 0.14 : 0.08,
    ),
  },
  '&:focus-visible': {
    outline: `2px solid ${theme.palette.primary.main}`,
    outlineOffset: 2,
  },
  '@media (hover: none)': {
    width: 44,
    height: 44,
  },
})

function ChatHeader({
  activeDocument,
  reading = null,
  conversationStatus,
  normalizedSessionId,
  sessionIdCopied,
  isResetting,
  isUnloadingPDF,
  prepButtonDisabled,
  prepButtonLabel,
  onCopySessionId,
  onResetConversation,
  onUnloadPDF,
  onOpenPrepDialog,
}: ChatHeaderProps) {
  const sessionPopoverId = useId()
  const [sessionPopoverAnchor, setSessionPopoverAnchor] = useState<HTMLElement | null>(null)
  const sessionPopoverOpen = Boolean(sessionPopoverAnchor)

  const activeDocumentName = activeDocument
    ? (activeDocument.filename?.trim() || activeDocument.id)
    : 'No paper loaded'
  const memoryFileCount =
    conversationStatus?.memory_stats?.memory_sizes?.short_term?.file_count ?? 0
  const memoryLabel = `${memoryFileCount} ${memoryFileCount === 1 ? 'item' : 'items'}`

  return (
    <Box
      component="header"
      data-testid="chat-header"
      sx={(theme) => ({
        flexShrink: 0,
        borderBottom: `1px solid ${theme.palette.divider}`,
        backgroundColor: theme.palette.background.paper,
      })}
    >
      <Box
        sx={{
          minHeight: 44,
          px: 1.5,
          py: 0.5,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1,
          flexWrap: 'wrap',
        }}
      >
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 1,
            minWidth: 0,
            flex: '1 1 auto',
          }}
        >
          <Typography
            component="h2"
            variant="subtitle2"
            sx={{
              fontWeight: 600,
              color: 'text.primary',
              whiteSpace: 'nowrap',
              flexShrink: 0,
            }}
          >
            Chat
          </Typography>

          {activeDocument && reading && (
            <>
              <Divider
                orientation="vertical"
                flexItem
                sx={{ height: 18, alignSelf: 'center', flexShrink: 0 }}
              />
              <Box
                sx={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 0.75,
                  minWidth: 0,
                  maxWidth: '100%',
                }}
              >
                <Typography
                  component="span"
                  variant="caption"
                  sx={{
                    color: 'text.secondary',
                    whiteSpace: 'nowrap',
                    flexShrink: 0,
                  }}
                >
                  Reading
                </Typography>

                {reading.isLoadingFiles ? (
                  <Typography
                    component="span"
                    variant="caption"
                    sx={{
                      color: 'text.secondary',
                      fontStyle: 'italic',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    Loading files…
                  </Typography>
                ) : reading.filesError ? (
                  <Stack
                    direction="row"
                    spacing={0.5}
                    role="alert"
                    sx={{ alignItems: 'center', minWidth: 0 }}
                  >
                    <Typography
                      component="span"
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.mode === 'dark'
                          ? theme.palette.warning.light
                          : theme.palette.warning.dark,
                        minWidth: 0,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      })}
                    >
                      {reading.filesError}
                    </Typography>
                    <Button
                      type="button"
                      size="small"
                      variant="text"
                      onClick={reading.onRetryLoadFiles}
                      sx={{
                        minWidth: 0,
                        minHeight: 28,
                        px: 0.75,
                        py: 0,
                        fontSize: '0.75rem',
                        fontWeight: 500,
                        flexShrink: 0,
                        '@media (hover: none)': {
                          minHeight: 44,
                        },
                      }}
                    >
                      Retry
                    </Button>
                  </Stack>
                ) : (
                  <FileReadingMenu
                    files={reading.readyFiles}
                    pendingSupplements={reading.pendingSupplements}
                    selectedFileIds={reading.selectedFileIds}
                    onChange={reading.onChange}
                    disabled={reading.disabled}
                    disabledReason={reading.disabledReason}
                    ariaLabel="Reading"
                  />
                )}
              </Box>
            </>
          )}
        </Box>

        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 0.75,
            flexShrink: 0,
          }}
        >
          <Tooltip title="Prepare the current chat scope for curation review">
            <Box component="span" sx={{ display: 'inline-flex' }}>
              <Button
                type="button"
                variant="contained"
                color="primary"
                size="small"
                disableElevation
                disabled={prepButtonDisabled}
                onClick={onOpenPrepDialog}
                startIcon={<FactCheckOutlinedIcon sx={{ fontSize: 16 }} />}
                sx={{
                  minHeight: 30,
                  px: 1.25,
                  fontSize: '0.8125rem',
                  fontWeight: 500,
                  whiteSpace: 'nowrap',
                  '@media (hover: none)': {
                    minHeight: 44,
                  },
                }}
              >
                {prepButtonLabel}
              </Button>
            </Box>
          </Tooltip>

          <Divider
            orientation="vertical"
            flexItem
            sx={{ height: 18, alignSelf: 'center', flexShrink: 0 }}
          />

          <Stack direction="row" spacing={0.25} sx={{ alignItems: 'center' }}>
            {activeDocument && (
              <Tooltip title={isUnloadingPDF ? 'Unloading active paper...' : 'Unload active paper'}>
                <Box component="span" sx={{ display: 'inline-flex' }}>
                  <IconButton
                    type="button"
                    size="small"
                    aria-label={isUnloadingPDF ? 'Unloading...' : 'Unload paper'}
                    disabled={isUnloadingPDF}
                    onClick={onUnloadPDF}
                    sx={quietHeaderIconButtonSx}
                  >
                    <CloseRoundedIcon sx={{ fontSize: 18 }} />
                  </IconButton>
                </Box>
              </Tooltip>
            )}

            <Tooltip title="Reset chat and clear all messages">
              <Box component="span" sx={{ display: 'inline-flex' }}>
                <IconButton
                  type="button"
                  size="small"
                  aria-label={isResetting ? 'Resetting...' : 'Reset Chat'}
                  disabled={isResetting}
                  onClick={onResetConversation}
                  sx={resetHeaderIconButtonSx}
                >
                  <RefreshRoundedIcon sx={{ fontSize: 18 }} />
                </IconButton>
              </Box>
            </Tooltip>

            <Tooltip title="Session details">
              <IconButton
                type="button"
                size="small"
                aria-label="Session details"
                aria-haspopup="dialog"
                aria-expanded={sessionPopoverOpen ? 'true' : undefined}
                aria-controls={sessionPopoverOpen ? sessionPopoverId : undefined}
                onClick={(event) => setSessionPopoverAnchor(event.currentTarget)}
                sx={quietHeaderIconButtonSx}
              >
                <InfoOutlinedIcon sx={{ fontSize: 18 }} />
              </IconButton>
            </Tooltip>
          </Stack>
        </Box>
      </Box>

      {activeDocument && reading?.saveError && (
        <Alert
          severity="warning"
          sx={{
            borderRadius: 0,
            py: 0.25,
            px: 1.5,
            borderTop: 1,
            borderColor: 'divider',
            fontSize: '0.75rem',
            '& .MuiAlert-icon': {
              fontSize: 16,
              py: 0.5,
              mr: 1,
            },
            '& .MuiAlert-message': {
              py: 0.5,
            },
          }}
        >
          {reading.saveError}
        </Alert>
      )}

      <Popover
        id={sessionPopoverId}
        open={sessionPopoverOpen}
        anchorEl={sessionPopoverAnchor}
        onClose={() => setSessionPopoverAnchor(null)}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
        slotProps={{
          paper: {
            role: 'dialog',
            'aria-label': 'Session details',
            sx: (theme) => ({
              mt: 0.75,
              width: 340,
              maxWidth: '92vw',
              p: 1.5,
              borderRadius: '8px',
              border: `1px solid ${theme.palette.divider}`,
              display: 'flex',
              flexDirection: 'column',
              gap: 1.25,
            }),
          },
        }}
      >
        <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
          Session details
        </Typography>

        <Stack spacing={1}>
          <Box>
            <Typography
              variant="caption"
              sx={{ display: 'block', color: 'text.secondary', fontWeight: 500 }}
            >
              Active paper
            </Typography>
            <Typography
              variant="body2"
              sx={{
                fontSize: '0.8125rem',
                color: 'text.primary',
                overflowWrap: 'anywhere',
                wordBreak: 'break-word',
              }}
            >
              {activeDocumentName}
            </Typography>
          </Box>

          <Box>
            <Typography
              variant="caption"
              sx={{ display: 'block', color: 'text.secondary', fontWeight: 500 }}
            >
              Session ID
            </Typography>
            {normalizedSessionId ? (
              <Stack
                direction="row"
                spacing={0.5}
                sx={{ alignItems: 'center', mt: 0.25, minWidth: 0 }}
              >
                <Typography
                  component="span"
                  sx={{
                    fontFamily: MONO_FONT_FAMILY,
                    fontSize: '0.75rem',
                    color: 'text.primary',
                    overflowWrap: 'anywhere',
                    wordBreak: 'break-word',
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {normalizedSessionId}
                </Typography>
                <Tooltip title="Copy session ID">
                  <IconButton
                    type="button"
                    size="small"
                    aria-label="Copy session ID"
                    onClick={onCopySessionId}
                    sx={(theme) => ({
                      width: 28,
                      height: 28,
                      borderRadius: '6px',
                      flexShrink: 0,
                      color: sessionIdCopied
                        ? theme.palette.success.main
                        : theme.palette.text.secondary,
                      '&:hover': {
                        color: sessionIdCopied
                          ? theme.palette.success.main
                          : theme.palette.text.primary,
                        backgroundColor: theme.palette.action.hover,
                      },
                      '@media (hover: none)': {
                        width: 44,
                        height: 44,
                      },
                    })}
                  >
                    {sessionIdCopied ? (
                      <CheckRoundedIcon sx={{ fontSize: 16 }} />
                    ) : (
                      <ContentCopyRoundedIcon sx={{ fontSize: 16 }} />
                    )}
                  </IconButton>
                </Tooltip>
                <Typography
                  component="span"
                  role="status"
                  aria-live="polite"
                  variant="caption"
                  sx={(theme) => ({
                    color: theme.palette.mode === 'dark'
                      ? theme.palette.success.light
                      : theme.palette.success.dark,
                    fontWeight: 500,
                    minWidth: sessionIdCopied ? 'auto' : 0,
                    whiteSpace: 'nowrap',
                  })}
                >
                  {sessionIdCopied ? 'Copied!' : ''}
                </Typography>
              </Stack>
            ) : (
              <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: 'text.secondary' }}>
                No active session
              </Typography>
            )}
          </Box>

          <Box>
            <Typography
              variant="caption"
              sx={{ display: 'block', color: 'text.secondary', fontWeight: 500 }}
            >
              Short-term memory
            </Typography>
            <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: 'text.primary' }}>
              {memoryLabel}
            </Typography>
          </Box>
        </Stack>
      </Popover>
    </Box>
  )
}

export default ChatHeader
