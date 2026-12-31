import { useEffect, useMemo, useState } from 'react'
import ChevronRightRoundedIcon from '@mui/icons-material/ChevronRightRounded'
import {
  Alert,
  Box,
  Button,
  FormControl,
  MenuItem,
  Pagination,
  Select,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TableSortLabel,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import { tactileButtonSx } from '@/components/common/buttonStyles'
import type {
  CurationPageInfo,
  CurationSessionFilters,
  CurationSessionSortField,
  CurationSessionSummary,
  CurationSortDirection,
} from '../types'
import BatchGroupRow from './BatchGroupRow'
import { useCurationFlowRunList } from './curationInventoryService'
import {
  formatNumber,
  formatRelativeTimestamp,
  formatSessionTimestamp,
  getAdapterLabel,
  getAdapterTagTokens,
  getDocumentIdentifierLine,
  getEvidenceLabel,
  getEvidenceTone,
  getStatusLabel,
  getStatusVisualTokens,
  getValidationBuckets,
  getValidationLabel,
  getValidationSegmentStyles,
} from './inventoryPresentation'

const COLUMN_COUNT = 6

export type InventoryViewMode = 'sessions' | 'flow_runs'

interface CurationInventoryTableProps {
  filters: CurationSessionFilters
  sessions: CurationSessionSummary[]
  pageInfo?: CurationPageInfo
  pageSize?: number
  sortBy: CurationSessionSortField
  sortDirection: CurationSortDirection
  viewMode?: InventoryViewMode
  hasActiveFilters: boolean
  isLoading: boolean
  isRefreshing: boolean
  errorMessage?: string
  hasPendingRestore?: boolean
  initialExpandedFlowRunId?: string | null
  initialFlowRunPage?: number | null
  onFlowRunExpansionChange?: (flowRunId: string, expanded: boolean, page: number) => void
  onFlowRunInteraction?: () => void
  onFlowRunRestoreReady?: () => void
  onSortChange: (field: CurationSessionSortField) => void
  onRowClick: (sessionId: string, options?: { flowRunId?: string; flowRunPage?: number }) => void
  onPageChange: (page: number) => void
  onPageSizeChange: (pageSize: number) => void
  onRetry: () => void
  onClearFilters: () => void
}

interface SortableHeaderProps {
  active: boolean
  align?: 'left' | 'right'
  defaultDirection?: CurationSortDirection
  direction: CurationSortDirection
  field: CurationSessionSortField
  label: string
  onSortChange: (field: CurationSessionSortField) => void
  width?: number
}

interface SessionTableRowProps {
  disabled?: boolean
  nested?: boolean
  onRowClick: (sessionId: string) => void
  session: CurationSessionSummary
}

function SortableHeader({
  active,
  align = 'left',
  defaultDirection = 'asc',
  direction,
  field,
  label,
  onSortChange,
  width,
}: SortableHeaderProps) {
  return (
    <TableCell
      align={align}
      sortDirection={active ? direction : false}
      sx={{ width }}
    >
      <TableSortLabel
        active={active}
        direction={active ? direction : defaultDirection}
        onClick={() => onSortChange(field)}
      >
        {label}
      </TableSortLabel>
    </TableCell>
  )
}

function renderRangeLabel(pageInfo?: CurationPageInfo): string {
  if (!pageInfo || pageInfo.total_items === 0) {
    return 'Showing 0 sessions'
  }

  const start = (pageInfo.page - 1) * pageInfo.page_size + 1
  const end = Math.min(pageInfo.page * pageInfo.page_size, pageInfo.total_items)

  return `Showing ${formatNumber(start)}-${formatNumber(end)} of ${formatNumber(pageInfo.total_items)} sessions`
}

function renderFlowRunRangeLabel(flowRunCount: number): string {
  return `Showing ${formatNumber(flowRunCount)} ${flowRunCount === 1 ? 'flow run' : 'flow runs'}`
}

function buildChecksEvidenceTooltip(session: CurationSessionSummary): string {
  const buckets = getValidationBuckets(session.validation)
  const checksSummary = session.validation
    ? session.validation.state === 'completed' || session.validation.state === 'stale'
      ? `${buckets.success} valid, ${buckets.warning} warnings, ${buckets.error} errors${buckets.neutral > 0 ? `, ${buckets.neutral} skipped` : ''}`
      : getValidationLabel(session.validation)
    : 'Not checked'

  const evidenceSummary = session.evidence
    ? `${session.evidence.resolved_anchor_count} of ${session.evidence.total_anchor_count} anchors resolved (${session.evidence.viewer_highlightable_anchor_count} highlightable)`
    : 'No evidence anchors'

  return `Checks: ${checksSummary} · Evidence: ${evidenceSummary}`
}

function SessionTableRow({
  disabled = false,
  nested = false,
  onRowClick,
  session,
}: SessionTableRowProps) {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'
  const statusTokens = getStatusVisualTokens(theme, session.status)
  const adapterTokens = getAdapterTagTokens(theme, session.adapter)
  const validationSegments = getValidationSegmentStyles(theme, session.validation)

  const reviewedCount = session.progress.reviewed_candidates
  const totalCount = session.progress.total_candidates
  const hiddenCount = session.progress.hidden_candidates ?? 0
  const progressPercent = totalCount > 0
    ? Math.min(100, Math.round((reviewedCount / totalCount) * 100))
    : 0
  const progressTooltip = `${reviewedCount} of ${totalCount} reviewed${hiddenCount > 0 ? ` · ${hiddenCount} hidden` : ''}`

  const identifierLine = getDocumentIdentifierLine(session, { nested })
  const relativeUpdated = formatRelativeTimestamp(session.last_worked_at)
  const updatedTooltip = (
    <Stack spacing={0.25}>
      <Box component="span">{`Prepared: ${formatSessionTimestamp(session.prepared_at)}`}</Box>
      <Box component="span">
        {`Last worked: ${session.last_worked_at ? formatSessionTimestamp(session.last_worked_at) : 'Not started'}`}
      </Box>
    </Stack>
  )

  return (
    <TableRow
      aria-disabled={disabled || undefined}
      hover={!disabled}
      key={session.session_id}
      onClick={() => {
        if (!disabled) {
          onRowClick(session.session_id)
        }
      }}
      onKeyDown={(event) => {
        if (!disabled && (event.key === 'Enter' || event.key === ' ')) {
          event.preventDefault()
          onRowClick(session.session_id)
        }
      }}
      role="button"
      sx={{
        backgroundColor: nested ? alpha(theme.palette.info.main, isDark ? 0.06 : 0.04) : undefined,
        cursor: disabled ? 'default' : 'pointer',
        '& td': {
          borderBottomColor: 'divider',
          py: 1.125,
          px: 1.75,
          verticalAlign: 'middle',
        },
        '&:hover .row-chevron, &:focus-visible .row-chevron': {
          opacity: 1,
          transform: 'translateX(2px)',
          color: theme.palette.text.primary,
        },
        '&:focus-visible': {
          outline: `2px solid ${theme.palette.primary.main}`,
          outlineOffset: -2,
        },
      }}
      tabIndex={0}
    >
      {/* 1. Status (Role 2 static pill: 999px radius, 24px height, 6px dot + soft alpha tint) */}
      <TableCell>
        <Box
          component="span"
          data-testid={`session-status-pill-${session.status}`}
          sx={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 0.75,
            height: 24,
            px: 1.125,
            borderRadius: 999,
            border: '1px solid',
            borderColor: statusTokens.borderColor,
            backgroundColor: statusTokens.backgroundColor,
            color: statusTokens.textColor,
            fontSize: '0.75rem',
            fontWeight: 500,
            lineHeight: 1,
            whiteSpace: 'nowrap',
            cursor: 'default',
          }}
        >
          <Box
            aria-hidden
            component="span"
            sx={{
              width: 6,
              height: 6,
              borderRadius: '50%',
              backgroundColor: statusTokens.dotColor,
              flexShrink: 0,
            }}
          />
          {getStatusLabel(session.status)}
        </Box>
      </TableCell>

      {/* 2. Paper (Bold title + quiet monospace identifier line) */}
      <TableCell sx={{ maxWidth: 420, pl: nested ? 4 : 1.75 }}>
        <Stack spacing={0.25} sx={{ minWidth: 0 }}>
          <Typography
            sx={{
              fontSize: '0.875rem',
              fontWeight: 600,
              lineHeight: 1.35,
              color: 'text.primary',
            }}
          >
            {session.document.title}
          </Typography>
          <Typography
            sx={{
              fontFamily: theme.typography.monoFontFamily,
              fontSize: '0.75rem',
              lineHeight: 1.3,
              color: 'text.secondary',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {identifierLine}
          </Typography>
        </Stack>
      </TableCell>

      {/* 3. Adapter (Compact 6px-radius metadata tag) */}
      <TableCell>
        <Box
          component="span"
          sx={{
            display: 'inline-flex',
            alignItems: 'center',
            height: 22,
            px: 1,
            borderRadius: '6px',
            border: '1px solid',
            borderColor: adapterTokens.borderColor,
            backgroundColor: adapterTokens.backgroundColor,
            color: adapterTokens.textColor,
            fontSize: '0.75rem',
            fontWeight: 500,
            lineHeight: 1,
            whiteSpace: 'nowrap',
          }}
        >
          {getAdapterLabel(session.adapter)}
        </Box>
      </TableCell>

      {/* 4. Progress (Mini progress bar + tabular-nums reviewed / total + hidden count) */}
      <TableCell>
        <Tooltip placement="top-start" title={progressTooltip}>
          <Stack spacing={0.375} sx={{ display: 'inline-flex', minWidth: 112 }}>
            <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
              <Box
                aria-hidden
                sx={{
                  width: 64,
                  height: 5,
                  borderRadius: 999,
                  overflow: 'hidden',
                  backgroundColor: alpha(theme.palette.text.primary, isDark ? 0.14 : 0.1),
                  flexShrink: 0,
                }}
              >
                <Box
                  sx={{
                    width: `${progressPercent}%`,
                    height: '100%',
                    borderRadius: 999,
                    backgroundColor: progressPercent === 100 && totalCount > 0
                      ? theme.palette.success.main
                      : theme.palette.primary.main,
                  }}
                />
              </Box>
              <Typography
                component="span"
                sx={{
                  fontFamily: theme.typography.monoFontFamily,
                  fontSize: '0.75rem',
                  fontWeight: 500,
                  color: 'text.primary',
                  whiteSpace: 'nowrap',
                }}
              >
                {`${reviewedCount} / ${totalCount}`}
              </Typography>
            </Stack>
            {hiddenCount > 0 && (
              <Typography
                component="span"
                sx={{
                  fontSize: '0.6875rem',
                  lineHeight: 1.2,
                  color: 'text.secondary',
                }}
              >
                {`${hiddenCount} hidden`}
              </Typography>
            )}
          </Stack>
        </Tooltip>
      </TableCell>

      {/* 5. Checks & Evidence (Merged concise readout + tooltip) */}
      <TableCell>
        <Tooltip placement="top-start" title={buildChecksEvidenceTooltip(session)}>
          <Stack spacing={0.375} sx={{ display: 'inline-flex' }}>
            <Stack direction="row" spacing={0.875} sx={{ alignItems: 'center' }}>
              <Box
                aria-hidden
                sx={{ display: 'flex', gap: 0.375, width: 64, flexShrink: 0 }}
              >
                {validationSegments.map((segment, index) => (
                  <Box
                    key={`${session.session_id}-validation-${index}`}
                    sx={{
                      backgroundColor: segment.color,
                      borderRadius: 999,
                      flex: segment.flex,
                      height: 5,
                    }}
                  />
                ))}
              </Box>
              <Typography
                component="span"
                sx={{
                  fontSize: '0.75rem',
                  color: 'text.secondary',
                  whiteSpace: 'nowrap',
                }}
              >
                {getValidationLabel(session.validation)}
              </Typography>
            </Stack>
            <Typography
              component="span"
              sx={{
                fontSize: '0.75rem',
                fontWeight: 500,
                lineHeight: 1.25,
                color: getEvidenceTone(theme, session.evidence),
                whiteSpace: 'nowrap',
              }}
            >
              {getEvidenceLabel(session.evidence)}
            </Typography>
          </Stack>
        </Tooltip>
      </TableCell>

      {/* 6. Updated (Relative timestamp + full Prepared/Last Worked tooltip + hover chevron) */}
      <TableCell align="right">
        <Tooltip placement="top-end" title={updatedTooltip}>
          <Stack
            direction="row"
            spacing={0.5}
            sx={{
              alignItems: 'center',
              justifyContent: 'flex-end',
              whiteSpace: 'nowrap',
            }}
          >
            <Typography
              component="span"
              sx={{
                fontSize: '0.75rem',
                color: 'text.secondary',
              }}
            >
              {relativeUpdated}
            </Typography>
            <ChevronRightRoundedIcon
              aria-hidden
              className="row-chevron"
              sx={{
                fontSize: 16,
                color: 'text.secondary',
                opacity: 0.35,
                transition: 'opacity 150ms ease, transform 150ms ease, color 150ms ease',
              }}
            />
          </Stack>
        </Tooltip>
      </TableCell>
    </TableRow>
  )
}

export default function CurationInventoryTable({
  filters,
  sessions,
  pageInfo,
  pageSize,
  sortBy,
  sortDirection,
  viewMode = 'sessions',
  hasActiveFilters,
  isLoading,
  isRefreshing,
  errorMessage,
  hasPendingRestore = false,
  initialExpandedFlowRunId = null,
  initialFlowRunPage = null,
  onFlowRunExpansionChange,
  onFlowRunInteraction,
  onFlowRunRestoreReady,
  onSortChange,
  onRowClick,
  onPageChange,
  onPageSizeChange,
  onRetry,
  onClearFilters,
}: CurationInventoryTableProps) {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'
  const effectivePageSize = pageSize ?? pageInfo?.page_size ?? 25

  const flowRunListQuery = useCurationFlowRunList(
    {
      filters,
    },
    {
      enabled: viewMode === 'flow_runs',
    }
  )

  const flowRunErrorMessage = flowRunListQuery.error instanceof Error
    ? flowRunListQuery.error.message
    : undefined
  const flowRuns = useMemo(
    () => flowRunListQuery.data?.flow_runs ?? [],
    [flowRunListQuery.data?.flow_runs],
  )
  const tableErrorMessage = viewMode === 'flow_runs' ? flowRunErrorMessage : errorMessage
  const tableIsLoading = viewMode === 'flow_runs' ? flowRunListQuery.isLoading : isLoading
  const tableIsRefreshing = viewMode === 'flow_runs' ? flowRunListQuery.isFetching : isRefreshing

  const [expandedGroupRestoredId, setExpandedGroupRestoredId] = useState<string | null>(null)

  useEffect(() => {
    if (!hasPendingRestore || viewMode !== 'flow_runs') {
      setExpandedGroupRestoredId(null)
    }
  }, [hasPendingRestore, viewMode])

  useEffect(() => {
    if (
      !hasPendingRestore
      || viewMode !== 'flow_runs'
      || flowRunListQuery.isLoading
      || flowRunListQuery.isFetching
      || flowRunListQuery.isPlaceholderData
      || !onFlowRunRestoreReady
    ) {
      return
    }
    if (
      !initialExpandedFlowRunId
      || !flowRuns.some((flowRun) => flowRun.flow_run_id === initialExpandedFlowRunId)
      || expandedGroupRestoredId === initialExpandedFlowRunId
    ) {
      onFlowRunRestoreReady()
    }
  }, [
    expandedGroupRestoredId,
    flowRunListQuery.isFetching,
    flowRunListQuery.isLoading,
    flowRunListQuery.isPlaceholderData,
    flowRuns,
    hasPendingRestore,
    initialExpandedFlowRunId,
    onFlowRunRestoreReady,
    viewMode,
  ])

  const renderSessionRow = (
    session: CurationSessionSummary,
    options?: { nested?: boolean; flowRunId?: string; flowRunPage?: number; disabled?: boolean }
  ) => (
    <SessionTableRow
      disabled={options?.disabled}
      key={`${options?.nested ? `nested-${session.session_id}` : session.session_id}`}
      nested={options?.nested}
      onRowClick={(sessionId) => {
        if (options?.disabled) {
          return
        }
        if (options?.flowRunId) {
          onRowClick(sessionId, {
            flowRunId: options.flowRunId,
            flowRunPage: options.flowRunPage,
          })
          return
        }
        onRowClick(sessionId)
      }}
      session={session}
    />
  )

  const headerRowSx = {
    backgroundColor: isDark
      ? alpha(theme.palette.common.white, 0.02)
      : alpha(theme.palette.text.primary, 0.02),
    '& th': {
      fontSize: '0.75rem',
      fontWeight: 600,
      color: 'text.secondary',
      py: 1,
      px: 1.75,
      borderBottomColor: 'divider',
      whiteSpace: 'nowrap',
    },
    '& .MuiTableSortLabel-root:focus-visible': {
      outline: `2px solid ${theme.palette.primary.main}`,
      outlineOffset: 2,
      borderRadius: '4px',
    },
  }

  return (
    <Box>
      <TableContainer sx={{ overflowX: 'auto' }}>
        <Table size="small" sx={{ minWidth: 880 }}>
          <TableHead>
            <TableRow sx={headerRowSx}>
              {viewMode === 'sessions' ? (
                <>
                  <SortableHeader
                    active={sortBy === 'status'}
                    direction={sortDirection}
                    field="status"
                    label="Status"
                    onSortChange={onSortChange}
                    width={136}
                  />
                  <SortableHeader
                    active={sortBy === 'document_title'}
                    direction={sortDirection}
                    field="document_title"
                    label="Paper"
                    onSortChange={onSortChange}
                  />
                  <SortableHeader
                    active={sortBy === 'adapter'}
                    direction={sortDirection}
                    field="adapter"
                    label="Adapter"
                    onSortChange={onSortChange}
                    width={148}
                  />
                  <SortableHeader
                    active={sortBy === 'candidate_count'}
                    direction={sortDirection}
                    field="candidate_count"
                    label="Progress"
                    onSortChange={onSortChange}
                    width={152}
                  />
                  <TableCell
                    sortDirection={
                      sortBy === 'validation' || sortBy === 'evidence'
                        ? sortDirection
                        : false
                    }
                    sx={{ width: 204 }}
                  >
                    <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center' }}>
                      <TableSortLabel
                        active={sortBy === 'validation'}
                        direction={sortBy === 'validation' ? sortDirection : 'desc'}
                        onClick={() => onSortChange('validation')}
                      >
                        Checks
                      </TableSortLabel>
                      <Box aria-hidden component="span" sx={{ color: 'text.disabled' }}>
                        /
                      </Box>
                      <TableSortLabel
                        active={sortBy === 'evidence'}
                        direction={sortBy === 'evidence' ? sortDirection : 'desc'}
                        onClick={() => onSortChange('evidence')}
                      >
                        Evidence
                      </TableSortLabel>
                    </Stack>
                  </TableCell>
                  <SortableHeader
                    active={sortBy === 'last_worked_at'}
                    align="right"
                    defaultDirection="desc"
                    direction={sortDirection}
                    field="last_worked_at"
                    label="Updated"
                    onSortChange={onSortChange}
                    width={152}
                  />
                </>
              ) : (
                <>
                  <TableCell sx={{ width: 136 }}>Status</TableCell>
                  <TableCell>Paper</TableCell>
                  <TableCell sx={{ width: 148 }}>Adapter</TableCell>
                  <TableCell sx={{ width: 152 }}>Progress</TableCell>
                  <TableCell sx={{ width: 204 }}>Checks / Evidence</TableCell>
                  <TableCell align="right" sx={{ width: 152 }}>Updated</TableCell>
                </>
              )}
            </TableRow>
          </TableHead>
          <TableBody>
            {tableErrorMessage ? (
              <TableRow>
                <TableCell colSpan={COLUMN_COUNT} sx={{ py: 4 }}>
                  <Alert
                    action={
                      <Button
                        color="inherit"
                        onClick={() => {
                          if (viewMode === 'flow_runs') {
                            void flowRunListQuery.refetch()
                            return
                          }
                          onRetry()
                        }}
                        size="small"
                      >
                        Try again
                      </Button>
                    }
                    severity="error"
                  >
                    {tableErrorMessage}
                  </Alert>
                </TableCell>
              </TableRow>
            ) : viewMode === 'flow_runs' ? (
              flowRuns.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={COLUMN_COUNT} sx={{ py: 6 }}>
                    <Stack spacing={1.25} sx={{ alignItems: 'center' }}>
                      <Typography sx={{ fontSize: '0.9375rem', fontWeight: 600 }}>
                        {tableIsLoading
                          ? 'Loading flow runs...'
                          : 'No batch flow runs match these filters.'}
                      </Typography>
                      <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                        {hasActiveFilters
                          ? 'Try clearing one or more filters to broaden the queue.'
                          : 'Grouped flow runs will appear here when multiple sessions share a batch identifier.'}
                      </Typography>
                      {hasActiveFilters && !tableIsLoading && (
                        <Button
                          onClick={onClearFilters}
                          size="small"
                          sx={tactileButtonSx}
                          variant="outlined"
                        >
                          Clear filters
                        </Button>
                      )}
                    </Stack>
                  </TableCell>
                </TableRow>
              ) : (
                flowRuns.map((flowRun) => {
                  const isRestoredGroup = flowRun.flow_run_id === initialExpandedFlowRunId
                  return (
                    <BatchGroupRow
                      colSpan={COLUMN_COUNT}
                      filters={filters}
                      flowRun={flowRun}
                      initialExpanded={isRestoredGroup}
                      initialPage={isRestoredGroup ? (initialFlowRunPage ?? 1) : 1}
                      key={flowRun.flow_run_id}
                      onFlowRunExpansionChange={onFlowRunExpansionChange}
                      onFlowRunInteraction={onFlowRunInteraction}
                      onRestoreReady={isRestoredGroup ? (flowRunId) => setExpandedGroupRestoredId(flowRunId) : undefined}
                      pageSize={effectivePageSize}
                      renderSessionRow={(session, options) => renderSessionRow(session, {
                        ...options,
                        flowRunId: flowRun.flow_run_id,
                      })}
                    />
                  )
                })
              )
            ) : sessions.length === 0 ? (
              <TableRow>
                <TableCell colSpan={COLUMN_COUNT} sx={{ py: 6 }}>
                  <Stack spacing={1.25} sx={{ alignItems: 'center' }}>
                    <Typography sx={{ fontSize: '0.9375rem', fontWeight: 600 }}>
                      {tableIsLoading ? 'Loading queue...' : 'No curation sessions match these filters.'}
                    </Typography>
                    <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                      {hasActiveFilters
                        ? 'Try clearing one or more filters to broaden the queue.'
                        : 'Prepared object review sessions will appear here once they are ready for review.'}
                    </Typography>
                    {hasActiveFilters && !tableIsLoading && (
                      <Button
                        onClick={onClearFilters}
                        size="small"
                        sx={tactileButtonSx}
                        variant="outlined"
                      >
                        Clear filters
                      </Button>
                    )}
                  </Stack>
                </TableCell>
              </TableRow>
            ) : (
              sessions.map((session) => renderSessionRow(session))
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <Stack
        direction={{ xs: 'column', md: 'row' }}
        spacing={1.5}
        sx={{
          alignItems: { xs: 'stretch', md: 'center' },
          justifyContent: 'space-between',
          borderTop: '1px solid',
          borderTopColor: 'divider',
          px: 2,
          py: 1.25,
        }}
      >
        <Stack
          direction="row"
          spacing={1.5}
          sx={{
            alignItems: 'center',
            flexWrap: 'wrap',
          }}
        >
          <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>
            {viewMode === 'flow_runs'
              ? renderFlowRunRangeLabel(flowRuns.length)
              : renderRangeLabel(pageInfo)}
          </Typography>
          {tableIsRefreshing && !tableIsLoading && (
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              Updating...
            </Typography>
          )}
        </Stack>

        {viewMode === 'sessions' ? (
          <Stack
            direction={{ xs: 'column', sm: 'row' }}
            spacing={1.5}
            sx={{ alignItems: { xs: 'stretch', sm: 'center' } }}
          >
            <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
              <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                Rows
              </Typography>
              <FormControl size="small">
                <Select
                  inputProps={{ 'aria-label': 'Rows per page' }}
                  onChange={(event) => onPageSizeChange(Number(event.target.value))}
                  sx={{
                    height: 30,
                    fontSize: '0.75rem',
                    borderRadius: '6px',
                  }}
                  value={String(effectivePageSize)}
                >
                  {[10, 25, 50, 100].map((pageSizeOption) => (
                    <MenuItem key={pageSizeOption} value={String(pageSizeOption)}>
                      {pageSizeOption}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
            </Stack>
            <Pagination
              color="primary"
              count={pageInfo?.total_pages || 1}
              onChange={(_event, nextPage) => onPageChange(nextPage)}
              page={pageInfo?.page || 1}
              siblingCount={1}
              size="small"
            />
          </Stack>
        ) : (
          <Typography variant="caption" sx={{ color: 'text.secondary' }}>
            Flow runs are ordered by latest activity. Expand a flow run to load its sessions.
          </Typography>
        )}
      </Stack>
    </Box>
  )
}
