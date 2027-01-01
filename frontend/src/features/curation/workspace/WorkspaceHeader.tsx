import { useEffect, useRef, useState, type ReactNode } from 'react'

import ArrowBackRoundedIcon from '@mui/icons-material/ArrowBackRounded'
import ContentCopyRoundedIcon from '@mui/icons-material/ContentCopyRounded'
import PictureInPictureAltRoundedIcon from '@mui/icons-material/PictureInPictureAltRounded'
import WarningAmberIcon from '@mui/icons-material/WarningAmber'
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'
import { Link as RouterLink } from 'react-router-dom'

import { tactileIconButtonSx } from '@/components/common/buttonStyles'
import type { PendingSupplement } from '@/components/pdfViewer/viewerFiles'
import {
  getAdapterLabel,
  getStatusLabel,
} from '@/features/curation/inventory/inventoryPresentation'
import type { CurationReviewSession } from '@/features/curation/types'
import {
  extractPendingSupplementsFromExtractionResults,
  formatCurationHeaderPendingLabel,
  formatCurationPendingSupplementsWarning,
} from '@/features/documents/pendingSupplements'
import { MONO_FONT_FAMILY } from '@/theme'

export interface WorkspaceHeaderProps {
  session: CurationReviewSession
  backHref?: string
  backState?: unknown
  navigationSlot?: ReactNode
  referenceSlot?: ReactNode
  isPdfVisible?: boolean
  onShowPdf?: () => void
  livePendingSupplements?: readonly PendingSupplement[]
}

function getPrimaryDocumentId(session: CurationReviewSession): string {
  if (session.document.pmid) {
    return `PMID:${session.document.pmid}`
  }
  if (session.document.doi) {
    return `DOI:${session.document.doi}`
  }
  return session.document.citation_label ?? session.document.document_id
}

function statusDotColor(status: CurationReviewSession['status']): string {
  if (status === 'submitted' || status === 'ready_for_submission') {
    return 'success.main'
  }
  if (status === 'paused' || status === 'rejected') {
    return 'warning.main'
  }
  return 'primary.main'
}

export default function WorkspaceHeader({
  session,
  backHref = '/curation',
  backState,
  navigationSlot,
  referenceSlot,
  isPdfVisible = true,
  onShowPdf,
  livePendingSupplements,
}: WorkspaceHeaderProps) {
  const [popoverAnchorEl, setPopoverAnchorEl] = useState<HTMLElement | null>(null)
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const copyTimerRef = useRef<number | null>(null)

  useEffect(() => () => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current)
    }
  }, [])

  const reviewedCount = session.progress.reviewed_candidates
  const totalCount = session.progress.total_candidates
  const progressPercent = totalCount > 0
    ? Math.min(100, Math.round((reviewedCount / totalCount) * 100))
    : 0
  const adapterLabel = getAdapterLabel(session.adapter)
  const statusLabel = getStatusLabel(session.status)
  const primaryDocId = getPrimaryDocumentId(session)
  const popoverOpen = Boolean(popoverAnchorEl)
  const resolvedLivePending = livePendingSupplements ?? session.document.pending_supplements ?? []
  const extractionPending =
    session.extraction_pending_supplements !== undefined
      ? session.extraction_pending_supplements
      : extractPendingSupplementsFromExtractionResults(session.extraction_results)
  const pendingPillLabel = formatCurationHeaderPendingLabel(
    resolvedLivePending,
    extractionPending,
  )
  const pendingPillTooltip = formatCurationPendingSupplementsWarning(
    resolvedLivePending,
    extractionPending,
  )

  const handleCopySessionId = async () => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current)
      copyTimerRef.current = null
    }
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard unavailable')
      }
      await navigator.clipboard.writeText(session.session_id)
      setCopyState('copied')
    } catch {
      setCopyState('failed')
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopyState('idle')
      copyTimerRef.current = null
    }, 2000)
  }

  return (
    <Box
      component="header"
      data-testid="workspace-header"
      sx={(theme) => ({
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        justifyContent: 'space-between',
        columnGap: 1.5,
        rowGap: 0.75,
        minHeight: 54,
        px: 1.75,
        py: 1,
        borderRadius: `${theme.shape.borderRadius}px ${theme.shape.borderRadius}px 0 0`,
        border: `1px solid ${theme.palette.divider}`,
        backgroundColor: theme.palette.background.paper,
      })}
    >
      {/* Left: Back button + optional Show PDF + Title & borderless metadata */}
      <Stack
        direction="row"
        spacing={1.25}
        sx={{
          alignItems: 'flex-start',
          minWidth: 0,
          flex: '1 1 240px',
        }}
      >
        <Tooltip title="Back to inventory">
          <IconButton
            aria-label="Back to inventory"
            component={RouterLink}
            size="small"
            state={backState}
            to={backHref}
            sx={tactileIconButtonSx}
          >
            <ArrowBackRoundedIcon sx={{ fontSize: 16 }} />
          </IconButton>
        </Tooltip>

        {!isPdfVisible && onShowPdf ? (
          <Button
            onClick={onShowPdf}
            size="small"
            startIcon={<PictureInPictureAltRoundedIcon sx={{ fontSize: 14 }} />}
            variant="outlined"
            sx={(theme) => ({
              height: 30,
              px: 1,
              flexShrink: 0,
              borderRadius: '6px',
              borderColor: theme.palette.divider,
              color: theme.palette.text.primary,
              fontSize: '0.75rem',
              fontWeight: 500,
              textTransform: 'none',
              whiteSpace: 'nowrap',
            })}
          >
            Show PDF
          </Button>
        ) : null}

        <Stack spacing={0.25} sx={{ minWidth: 0, flex: '1 1 auto' }}>
          <ButtonBase
            aria-expanded={popoverOpen}
            aria-haspopup="dialog"
            data-testid="workspace-paper-title-button"
            onClick={(event) => setPopoverAnchorEl(event.currentTarget)}
            title="Click for full paper details & Session ID"
            sx={(theme) => ({
              display: 'inline-flex',
              alignItems: 'center',
              maxWidth: '100%',
              justifyContent: 'flex-start',
              textAlign: 'left',
              borderRadius: '4px',
              color: theme.palette.text.primary,
              '&:hover': {
                color: theme.palette.primary.main,
                textDecoration: 'underline',
                textUnderlineOffset: '3px',
              },
              '&:focus-visible': {
                outline: `2px solid ${theme.palette.primary.main}`,
                outlineOffset: 2,
              },
            })}
          >
            <Typography
              component="h1"
              noWrap
              sx={{
                fontSize: '0.9375rem',
                fontWeight: 600,
                lineHeight: 1.3,
                letterSpacing: '-0.01em',
                color: 'inherit',
              }}
            >
              {session.document.title}
            </Typography>
          </ButtonBase>

          {/* Role 1: Plain borderless bare metadata separated by · dots */}
          <Stack
            data-testid="workspace-metadata-line"
            direction="row"
            spacing={0.75}
            useFlexGap
            sx={{
              alignItems: 'center',
              flexWrap: 'wrap',
              fontSize: '0.6875rem',
              lineHeight: 1.3,
              color: 'text.secondary',
              minWidth: 0,
            }}
          >
            <Typography
              component="span"
              sx={{
                fontFamily: MONO_FONT_FAMILY,
                fontSize: '0.6875rem',
                color: 'text.secondary',
                whiteSpace: 'nowrap',
              }}
            >
              {primaryDocId}
            </Typography>
            <Box aria-hidden component="span" sx={{ opacity: 0.45 }}>·</Box>
            <Typography
              component="span"
              sx={{
                fontSize: '0.6875rem',
                fontWeight: 500,
                color: 'text.secondary',
                whiteSpace: 'nowrap',
              }}
            >
              {adapterLabel}
            </Typography>
            <Box aria-hidden component="span" sx={{ opacity: 0.45 }}>·</Box>
            <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', whiteSpace: 'nowrap' }}>
              <Box
                aria-hidden
                component="span"
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: '50%',
                  backgroundColor: statusDotColor(session.status),
                  flexShrink: 0,
                }}
              />
              <Typography
                component="span"
                sx={{
                  fontSize: '0.6875rem',
                  color: 'text.secondary',
                }}
              >
                {statusLabel}
              </Typography>
            </Stack>
            {referenceSlot ? (
              <>
                <Box aria-hidden component="span" sx={{ opacity: 0.45 }}>·</Box>
                <Box sx={{ display: 'inline-flex', alignItems: 'center', minWidth: 0 }}>
                  {referenceSlot}
                </Box>
              </>
            ) : null}
            {pendingPillLabel && pendingPillTooltip ? (
              <Tooltip title={pendingPillTooltip} arrow>
                <Box
                  component="span"
                  data-testid="workspace-pending-supplements-pill"
                  sx={(theme) => ({
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 0.5,
                    height: 22,
                    px: 1,
                    borderRadius: '999px',
                    fontSize: '0.6875rem',
                    fontWeight: 500,
                    cursor: 'default',
                    whiteSpace: 'nowrap',
                    color: theme.palette.mode === 'dark'
                      ? theme.palette.warning.light
                      : theme.palette.warning.dark,
                    backgroundColor: alpha(
                      theme.palette.warning.main,
                      theme.palette.mode === 'dark' ? 0.14 : 0.1,
                    ),
                    border: `1px solid ${alpha(theme.palette.warning.main, 0.3)}`,
                  })}
                >
                  <WarningAmberIcon sx={{ fontSize: 16 }} />
                  {pendingPillLabel}
                </Box>
              </Tooltip>
            ) : null}
          </Stack>
        </Stack>
      </Stack>

      {/* Right: Quiet review progress readout + tactile session actions */}
      <Stack
        direction="row"
        spacing={1.25}
        useFlexGap
        sx={{
          alignItems: 'center',
          flexWrap: 'wrap',
          flexShrink: 0,
        }}
      >
        {/* Role 2: Quiet flat stat/progress readout (non-clickable) */}
        <Box
          data-testid="workspace-review-progress"
          title="Records accepted or rejected"
          sx={{
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'flex-end',
            gap: 0.5,
            pr: 0.5,
            flexShrink: 0,
          }}
        >
          <Typography
            component="span"
            sx={{
              fontSize: '0.6875rem',
              lineHeight: 1.2,
              color: 'text.secondary',
              whiteSpace: 'nowrap',
            }}
          >
            <Box component="strong" sx={{ color: 'text.primary', fontWeight: 600 }}>
              {reviewedCount}
            </Box>
            {' / '}
            {totalCount}
            {' reviewed'}
          </Typography>
          <Box
            aria-label={`Review progress: ${reviewedCount} of ${totalCount} reviewed`}
            aria-valuemax={totalCount}
            aria-valuemin={0}
            aria-valuenow={reviewedCount}
            role="progressbar"
            sx={(theme) => ({
              width: 72,
              height: 4,
              borderRadius: 99,
              backgroundColor: theme.palette.divider,
              overflow: 'hidden',
            })}
          >
            <Box
              sx={(theme) => ({
                height: '100%',
                width: `${progressPercent}%`,
                backgroundColor: theme.palette.success.main,
                borderRadius: 99,
                transition: 'width 200ms ease',
              })}
            />
          </Box>
        </Box>

        {navigationSlot ? (
          <Stack
            direction="row"
            spacing={0.75}
            data-testid="workspace-header-navigation-slot"
            sx={{ alignItems: 'center', flexShrink: 0 }}
          >
            {navigationSlot}
          </Stack>
        ) : null}
      </Stack>

      {/* Paper Metadata & Session ID Popover */}
      <Popover
        anchorEl={popoverAnchorEl}
        anchorOrigin={{ horizontal: 'left', vertical: 'bottom' }}
        onClose={() => setPopoverAnchorEl(null)}
        open={popoverOpen}
        slotProps={{
          paper: {
            role: 'dialog',
            'aria-label': 'Paper details',
            sx: (theme) => ({
              mt: 0.75,
              width: 390,
              maxWidth: '92vw',
              p: 1.75,
              borderRadius: '10px',
              border: `1px solid ${theme.palette.divider}`,
              display: 'flex',
              flexDirection: 'column',
              gap: 1.25,
            }),
          },
        }}
        transformOrigin={{ horizontal: 'left', vertical: 'top' }}
      >
        <Typography sx={{ fontSize: '0.875rem', fontWeight: 600, lineHeight: 1.4 }}>
          {session.document.title}
        </Typography>

        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: '76px 1fr',
            gap: 0.75,
            fontSize: '0.75rem',
            alignItems: 'baseline',
          }}
        >
          <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>PMID</Typography>
          <Typography
            sx={{
              fontFamily: MONO_FONT_FAMILY,
              fontSize: '0.75rem',
            }}
          >
            {session.document.pmid ?? '—'}
          </Typography>

          <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>DOI</Typography>
          <Typography
            sx={{
              fontFamily: MONO_FONT_FAMILY,
              fontSize: '0.75rem',
              overflowWrap: 'anywhere',
            }}
          >
            {session.document.doi ?? '—'}
          </Typography>

          <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>Adapter</Typography>
          <Typography sx={{ fontSize: '0.75rem' }}>{adapterLabel}</Typography>

          <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>Status</Typography>
          <Typography sx={{ fontSize: '0.75rem' }}>{statusLabel}</Typography>

          <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>Session</Typography>
          <Typography
            sx={{
              fontFamily: MONO_FONT_FAMILY,
              fontSize: '0.75rem',
              overflowWrap: 'anywhere',
            }}
          >
            {session.session_id}
          </Typography>
        </Box>

        <Stack
          direction="row"
          spacing={0.75}
          sx={{
            justifyContent: 'flex-end',
            borderTop: 1,
            borderColor: 'divider',
            pt: 1,
          }}
        >
          <Button
            color={copyState === 'failed' ? 'warning' : 'primary'}
            onClick={() => void handleCopySessionId()}
            size="small"
            startIcon={<ContentCopyRoundedIcon sx={{ fontSize: 13 }} />}
            variant="outlined"
            sx={{
              height: 26,
              fontSize: '0.75rem',
              fontWeight: 500,
              textTransform: 'none',
            }}
          >
            {copyState === 'copied'
              ? 'Copied'
              : copyState === 'failed'
                ? 'Copy failed'
                : 'Copy Session ID'}
          </Button>
          <Button
            onClick={() => setPopoverAnchorEl(null)}
            size="small"
            variant="outlined"
            sx={{
              height: 26,
              fontSize: '0.75rem',
              fontWeight: 500,
              textTransform: 'none',
            }}
          >
            Close
          </Button>
        </Stack>
      </Popover>
    </Box>
  )
}
