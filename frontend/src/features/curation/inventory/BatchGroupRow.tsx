import KeyboardArrowDownRoundedIcon from '@mui/icons-material/KeyboardArrowDownRounded'
import KeyboardArrowRightRoundedIcon from '@mui/icons-material/KeyboardArrowRightRounded'
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Pagination,
  Stack,
  TableCell,
  TableRow,
  Typography,
} from '@mui/material'
import { useTheme } from '@mui/material/styles'
import { Fragment, type ReactNode, useEffect, useRef, useState } from 'react'

import type {
  CurationFlowRunSummary,
  CurationPageInfo,
  CurationSessionFilters,
  CurationSessionSummary,
} from '../types'
import { formatNumber, formatSessionDate } from './inventoryPresentation'
import {
  buildCurationFlowRunSessionsQueryParams,
  useCurationFlowRunSessions,
} from './curationInventoryService'

interface BatchGroupRowProps {
  colSpan: number
  filters: CurationSessionFilters
  flowRun: CurationFlowRunSummary
  initialExpanded?: boolean
  initialPage?: number
  onFlowRunExpansionChange?: (flowRunId: string, expanded: boolean, page: number) => void
  onFlowRunInteraction?: () => void
  onRestoreReady?: (flowRunId: string) => void
  pageSize?: number
  renderSessionRow: (
    session: CurationSessionSummary,
    options?: { nested?: boolean; flowRunPage?: number; disabled?: boolean }
  ) => ReactNode
}

function renderRangeLabel(pageInfo?: CurationPageInfo): string {
  if (!pageInfo || pageInfo.total_items === 0) {
    return 'Showing 0 sessions'
  }

  const start = (pageInfo.page - 1) * pageInfo.page_size + 1
  const end = Math.min(pageInfo.page * pageInfo.page_size, pageInfo.total_items)

  return `Showing ${start}-${end} of ${pageInfo.total_items} sessions`
}

function buildFlowRunPagingContextKey(
  flowRunId: string,
  filters: CurationSessionFilters,
  pageSize: number
): string {
  const params = buildCurationFlowRunSessionsQueryParams({
    flow_run_id: flowRunId,
    filters,
    page_size: pageSize,
  })

  return `${flowRunId}?${params.toString()}`
}

export default function BatchGroupRow({
  colSpan,
  filters,
  flowRun,
  initialExpanded = false,
  initialPage = 1,
  onFlowRunExpansionChange,
  onFlowRunInteraction,
  onRestoreReady,
  pageSize = 25,
  renderSessionRow,
}: BatchGroupRowProps) {
  const theme = useTheme()
  const [expanded, setExpanded] = useState(initialExpanded)
  const [page, setPage] = useState(() => (initialPage >= 1 ? initialPage : 1))
  const pagingContextKey = buildFlowRunPagingContextKey(flowRun.flow_run_id, filters, pageSize)
  const previousPagingContextKey = useRef(pagingContextKey)
  const restoreNotifiedRef = useRef(false)
  const hasPagingContextChanged = previousPagingContextKey.current !== pagingContextKey
  // Clamp back to page 1 as soon as the grouped request scope changes to avoid false empty states.
  const currentPage = hasPagingContextChanged ? 1 : page

  useEffect(() => {
    if (!initialExpanded) {
      restoreNotifiedRef.current = false
      return
    }
    restoreNotifiedRef.current = false
    setExpanded(true)
    if (initialPage >= 1) {
      setPage(initialPage)
    }
  }, [initialExpanded, initialPage])

  useEffect(() => {
    if (!hasPagingContextChanged) {
      return
    }

    previousPagingContextKey.current = pagingContextKey
    setPage(1)
  }, [hasPagingContextChanged, pagingContextKey])

  const sessionsQuery = useCurationFlowRunSessions(
    {
      flow_run_id: flowRun.flow_run_id,
      filters,
      page: currentPage,
      page_size: pageSize,
    },
    {
      enabled: expanded,
    }
  )

  const errorMessage = sessionsQuery.error instanceof Error ? sessionsQuery.error.message : undefined
  const pageInfo = sessionsQuery.data?.page_info
  const sessions = sessionsQuery.data?.sessions ?? []
  const displayedPage = sessionsQuery.isPlaceholderData
    ? (pageInfo?.page ?? currentPage)
    : currentPage
  const needsPageClamp = Boolean(
    !sessionsQuery.isFetching
    && !sessionsQuery.isPlaceholderData
    && pageInfo
    && pageInfo.total_pages > 0
    && currentPage > pageInfo.total_pages
  )

  useEffect(() => {
    onFlowRunExpansionChange?.(flowRun.flow_run_id, expanded, displayedPage)
  }, [displayedPage, expanded, flowRun.flow_run_id, onFlowRunExpansionChange])

  useEffect(() => () => {
    onFlowRunExpansionChange?.(flowRun.flow_run_id, false, 1)
  }, [flowRun.flow_run_id, onFlowRunExpansionChange])

  useEffect(() => {
    if (needsPageClamp && pageInfo) {
      setPage(pageInfo.total_pages)
    }
  }, [needsPageClamp, pageInfo])

  useEffect(() => {
    if (
      !initialExpanded
      || restoreNotifiedRef.current
      || !expanded
      || sessionsQuery.isLoading
      || sessionsQuery.isFetching
      || sessionsQuery.isPlaceholderData
      || needsPageClamp
    ) {
      return
    }
    restoreNotifiedRef.current = true
    onRestoreReady?.(flowRun.flow_run_id)
  }, [
    expanded,
    flowRun.flow_run_id,
    initialExpanded,
    needsPageClamp,
    onRestoreReady,
    sessionsQuery.isFetching,
    sessionsQuery.isLoading,
    sessionsQuery.isPlaceholderData,
  ])

  const toggleExpanded = () => {
    onFlowRunInteraction?.()
    setExpanded((currentValue) => !currentValue)
  }

  const flowRunLabel = flowRun.display_label || flowRun.flow_run_id

  return (
    <Fragment>
      <TableRow
        aria-expanded={expanded}
        hover
        onClick={toggleExpanded}
        onKeyDown={(event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault()
            toggleExpanded()
          }
        }}
        role="button"
        sx={{
          backgroundColor: 'action.hover',
          cursor: 'pointer',
          '& td': {
            borderBottomColor: 'divider',
            py: 1.125,
            px: 1.75,
          },
          '&:focus-visible': {
            outline: `2px solid ${theme.palette.primary.main}`,
            outlineOffset: -2,
          },
        }}
        tabIndex={0}
      >
        <TableCell colSpan={colSpan}>
          <Stack
            direction={{ xs: 'column', md: 'row' }}
            spacing={1}
            sx={{
              alignItems: { xs: 'flex-start', md: 'center' },
              justifyContent: 'space-between',
            }}
          >
            <Stack
              direction="row"
              spacing={1}
              useFlexGap
              sx={{
                alignItems: 'center',
                flexWrap: 'wrap',
              }}
            >
              {expanded ? (
                <KeyboardArrowDownRoundedIcon sx={{ fontSize: 18, color: 'text.secondary' }} />
              ) : (
                <KeyboardArrowRightRoundedIcon sx={{ fontSize: 18, color: 'text.secondary' }} />
              )}
              <Typography sx={{ fontSize: '0.8125rem', fontWeight: 600 }}>
                {`Flow run ${flowRunLabel}`}
              </Typography>
              <Stack
                direction="row"
                spacing={0.75}
                sx={{
                  alignItems: 'center',
                  flexWrap: 'wrap',
                  color: 'text.secondary',
                  fontSize: '0.75rem',
                }}
              >
                <Box component="span">{`${formatNumber(flowRun.session_count)} sessions`}</Box>
                <Box aria-hidden component="span">·</Box>
                <Box component="span">{`${formatNumber(flowRun.reviewed_count)} reviewed`}</Box>
                <Box aria-hidden component="span">·</Box>
                <Box component="span">{`${formatNumber(flowRun.pending_count)} pending`}</Box>
                <Box aria-hidden component="span">·</Box>
                <Box component="span">{`${formatNumber(flowRun.submitted_count)} submitted`}</Box>
              </Stack>
            </Stack>
            <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>
              {flowRun.last_activity_at
                ? `Last activity ${formatSessionDate(flowRun.last_activity_at)}`
                : 'No activity yet'}
            </Typography>
          </Stack>
        </TableCell>
      </TableRow>

      {expanded && errorMessage && (
        <TableRow>
          <TableCell colSpan={colSpan} sx={{ py: 2 }}>
            <Alert
              action={
                <Button color="inherit" onClick={() => void sessionsQuery.refetch()} size="small">
                  Try again
                </Button>
              }
              severity="error"
            >
              {errorMessage}
            </Alert>
          </TableCell>
        </TableRow>
      )}

      {expanded && !errorMessage && sessionsQuery.isLoading && (
        <TableRow>
          <TableCell colSpan={colSpan} sx={{ py: 3 }}>
            <Stack
              direction="row"
              spacing={1.5}
              sx={{
                alignItems: 'center',
                justifyContent: 'center',
              }}
            >
              <CircularProgress size={16} />
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                Loading flow-run sessions...
              </Typography>
            </Stack>
          </TableCell>
        </TableRow>
      )}

      {expanded &&
        !errorMessage &&
        !sessionsQuery.isLoading &&
        sessions.map((session) => renderSessionRow(session, {
          nested: true,
          flowRunPage: displayedPage,
          disabled: sessionsQuery.isPlaceholderData,
        }))}

      {expanded && !errorMessage && !sessionsQuery.isLoading && sessions.length === 0 && (
        <TableRow>
          <TableCell colSpan={colSpan} sx={{ py: 3 }}>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              No sessions matched this flow run.
            </Typography>
          </TableCell>
        </TableRow>
      )}

      {expanded && !errorMessage && pageInfo && pageInfo.total_pages > 1 && (
        <TableRow>
          <TableCell colSpan={colSpan} sx={{ py: 1.5 }}>
            <Stack
              direction={{ xs: 'column', md: 'row' }}
              spacing={1.5}
              sx={{
                alignItems: { xs: 'stretch', md: 'center' },
                justifyContent: 'space-between',
              }}
            >
              <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                {renderRangeLabel(pageInfo)}
              </Typography>
              <Pagination
                color="primary"
                count={pageInfo.total_pages || 1}
                onChange={(_event, nextPage) => {
                  onFlowRunInteraction?.()
                  setPage(nextPage)
                }}
                page={pageInfo.page || 1}
                size="small"
              />
            </Stack>
          </TableCell>
        </TableRow>
      )}
    </Fragment>
  )
}
