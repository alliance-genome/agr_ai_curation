import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'

import PushPinOutlinedIcon from '@mui/icons-material/PushPinOutlined'
import PushPinRoundedIcon from '@mui/icons-material/PushPinRounded'
import {
  Box,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from '@mui/material'
import { alpha, useMediaQuery, useTheme } from '@mui/material'
import { lighten } from '@mui/material/styles'

import {
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
  type HorizontalGridColumn,
  type HorizontalGridContextCell,
  type HorizontalGridFieldCell,
  type HorizontalGridModel,
  type HorizontalGridRow,
} from './horizontalGridModel'
import { HORIZONTAL_GRID_UNRESOLVED_TEXT } from './horizontalGridFormatting'
import {
  HorizontalGridOverrideBadge,
  HorizontalGridRationaleLine,
  HorizontalGridResolutionLines,
} from './HorizontalGridCells'

const CONTEXT_COLUMN_WIDTH = 212
const FIELD_COLUMN_WIDTH = 176
const ACTION_COLUMN_WIDTH = 112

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

export type HorizontalGridDensity = 'compact' | 'comfortable'

export interface HorizontalGridContextRenderArgs {
  cell: HorizontalGridContextCell
  row: HorizontalGridRow
}

export interface HorizontalGridFieldRenderArgs {
  cell: HorizontalGridFieldCell
  column: HorizontalGridColumn
  row: HorizontalGridRow
}

export interface HorizontalCurationGridProps {
  model: HorizontalGridModel
  caption?: string
  accessibleLabel?: string
  rowActionsLabel?: string
  density?: HorizontalGridDensity
  pinnedColumnKeys?: string[]
  onPinnedColumnKeysChange?: (nextKeys: string[]) => void
  onSelectCandidate?: (candidateId: string) => void
  renderContextCell?: (args: HorizontalGridContextRenderArgs) => ReactNode
  renderFieldCell?: (args: HorizontalGridFieldRenderArgs) => ReactNode
  renderCellActions?: (args: HorizontalGridFieldRenderArgs) => ReactNode
  renderRowActions?: (row: HorizontalGridRow) => ReactNode
  selectedCandidateId?: string | null
  footerSlot?: ReactNode
  hideFooter?: boolean
  emptyState?: ReactNode
}

function DefaultContextCell({ cell }: HorizontalGridContextRenderArgs) {
  return (
    <Stack spacing={0.25} sx={{ minWidth: 0, px: '10px', py: '8px' }}>
      <Typography noWrap sx={{ fontSize: '0.8125rem', fontWeight: 600, lineHeight: 1.3 }}>
        {cell.value.identityLabel}
      </Typography>
      {cell.value.secondaryLabel ? (
        <Typography noWrap sx={{ fontSize: '0.6875rem', color: 'text.secondary', lineHeight: 1.3 }}>
          {cell.value.secondaryLabel}
        </Typography>
      ) : null}
      <HorizontalGridRationaleLine rationale={cell.value.rationale} />
    </Stack>
  )
}

function DefaultFieldCell({ cell }: HorizontalGridFieldRenderArgs) {
  if (!cell.hasField) {
    return (
      <Typography
        sx={{
          color: 'text.disabled',
          fontSize: '0.75rem',
          fontStyle: 'italic',
        }}
      >
        Not available
      </Typography>
    )
  }

  const value = cell.displayText
  return (
    <Stack sx={{ minWidth: 0 }} spacing={0.25}>
      <Typography
        aria-label={value === null ? 'Empty value' : undefined}
        color={value === HORIZONTAL_GRID_UNRESOLVED_TEXT ? 'error.main' : 'text.primary'}
        data-slot="field-value"
        sx={{
          fontSize: '0.8125rem',
          fontWeight: 500,
          lineHeight: 1.3,
          overflowWrap: 'anywhere',
          whiteSpace: 'pre-wrap',
        }}
      >
        {value ?? '—'}
      </Typography>
      <HorizontalGridOverrideBadge cell={cell} />
      <HorizontalGridResolutionLines cell={cell} />
    </Stack>
  )
}

function orderedFieldColumns(
  columns: readonly HorizontalGridColumn[],
  pinnedColumnKeys: readonly string[],
): HorizontalGridColumn[] {
  const fieldColumns = columns.filter((column) => column.kind === 'field')
  const columnsByKey = new Map(fieldColumns.map((column) => [column.key, column]))
  const pinnedColumns = pinnedColumnKeys.flatMap((key) => {
    const column = columnsByKey.get(key)
    return column ? [column] : []
  })
  const pinnedKeys = new Set(pinnedColumnKeys)

  return [...pinnedColumns, ...fieldColumns.filter((column) => !pinnedKeys.has(column.key))]
}

export default function HorizontalCurationGrid({
  model,
  caption = 'Curation records arranged by field',
  accessibleLabel = 'Horizontally scrollable curation grid',
  rowActionsLabel = 'Decision',
  density = 'comfortable',
  pinnedColumnKeys: controlledPinnedKeys,
  onPinnedColumnKeysChange,
  onSelectCandidate,
  renderContextCell = (args) => <DefaultContextCell {...args} />,
  renderFieldCell = (args) => <DefaultFieldCell {...args} />,
  renderCellActions,
  renderRowActions,
  selectedCandidateId = null,
  footerSlot,
  hideFooter = false,
  emptyState,
}: HorizontalCurationGridProps) {
  const theme = useTheme()
  const reducedMotion = useMediaQuery('(prefers-reduced-motion: reduce)')
  const descriptionId = useId()
  const scrollRegionRef = useRef<HTMLDivElement>(null)
  const [internalPinnedColumnKeys, setInternalPinnedColumnKeys] = useState<string[]>([])
  const [announcement, setAnnouncement] = useState('')

  const pinnedColumnKeys = controlledPinnedKeys ?? internalPinnedColumnKeys

  const setPinnedColumnKeys = (updater: string[] | ((current: string[]) => string[])) => {
    const next = typeof updater === 'function' ? updater(pinnedColumnKeys) : updater
    if (onPinnedColumnKeysChange) {
      onPinnedColumnKeysChange(next)
    } else {
      setInternalPinnedColumnKeys(next)
    }
  }

  const contextColumn = model.columns.find(
    (column) => column.key === HORIZONTAL_GRID_CONTEXT_COLUMN_KEY && column.kind === 'context',
  )
  const activePinnedColumnKeys = useMemo(
    () => {
      const fieldColumnKeys = new Set(
        model.columns.filter((column) => column.kind === 'field').map((column) => column.key),
      )
      return pinnedColumnKeys.filter((key) => fieldColumnKeys.has(key))
    },
    [model.columns, pinnedColumnKeys],
  )
  const displayColumns = useMemo(
    () => orderedFieldColumns(model.columns, activePinnedColumnKeys),
    [activePinnedColumnKeys, model.columns],
  )

  useEffect(() => {
    const scrollRegion = scrollRegionRef.current
    if (!scrollRegion) {
      return
    }

    const handleWheel = (event: WheelEvent) => {
      if (!event.shiftKey || Math.abs(event.deltaY) < Math.abs(event.deltaX)) {
        return
      }

      event.preventDefault()
      scrollRegion.scrollLeft += event.deltaY
    }

    scrollRegion.addEventListener('wheel', handleWheel, { passive: false })
    return () => scrollRegion.removeEventListener('wheel', handleWheel)
  }, [])

  if (!contextColumn) {
    throw new Error('Horizontal grid model requires its canonical context column')
  }

  const tableMinWidth =
    CONTEXT_COLUMN_WIDTH + displayColumns.length * FIELD_COLUMN_WIDTH + ACTION_COLUMN_WIDTH
  const surfaceColor = theme.palette.background.paper
  // Sticky cells must be opaque or scrolled text remains visible beneath them.
  const headerColor = theme.palette.mode === 'dark'
    ? lighten(surfaceColor, 0.03)
    : '#f8fafd'
  const pinnedHeaderColor = theme.palette.mode === 'dark'
    ? lighten(surfaceColor, 0.06)
    : '#f1f5fa'
  const selectedRowBg = theme.palette.mode === 'dark'
    ? lighten(surfaceColor, 0.07)
    : '#eef5fc'
  const hoverRowBg = theme.palette.mode === 'dark'
    ? lighten(surfaceColor, 0.04)
    : '#f6f9fd'
  const selectedRow = model.rows.find((row) => row.candidateId === selectedCandidateId) ?? null

  const togglePin = (column: HorizontalGridColumn) => {
    const isPinned = pinnedColumnKeys.includes(column.key)
    setPinnedColumnKeys((current) =>
      isPinned ? current.filter((key) => key !== column.key) : [...current, column.key],
    )
    setAnnouncement(
      isPinned
        ? `${column.label} column unpinned`
        : `${column.label} column pinned beside ${contextColumn.label}`,
    )
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.target !== event.currentTarget) {
      return
    }

    if (event.key === 'ArrowRight') {
      event.preventDefault()
      event.currentTarget.scrollLeft += FIELD_COLUMN_WIDTH
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault()
      event.currentTarget.scrollLeft -= FIELD_COLUMN_WIDTH
    }
  }

  const stickyCellSx = (
    side: 'left' | 'right',
    offset: number,
    isHeader: boolean,
    isLastPinned = false,
    bodyColor = surfaceColor,
  ) => ({
    [side]: offset,
    position: 'sticky' as const,
    zIndex: isHeader ? 8 : 5,
    backgroundColor: isHeader
      ? (side === 'left' ? pinnedHeaderColor : headerColor)
      : bodyColor,
    boxShadow: isLastPinned
      ? `2px 0 6px ${alpha(theme.palette.common.black, theme.palette.mode === 'dark' ? 0.24 : 0.08)}`
      : side === 'right'
        ? `-2px 0 6px ${alpha(theme.palette.common.black, theme.palette.mode === 'dark' ? 0.2 : 0.06)}`
        : undefined,
  })

  return (
    <Box
      data-density={density}
      data-reduced-motion={reducedMotion ? 'true' : 'false'}
      data-theme-mode={theme.palette.mode}
      data-testid="horizontal-curation-grid"
      sx={{
        position: 'relative',
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
        backgroundColor: surfaceColor,
        '&[data-density="compact"] [data-slot="field-resolution"]': {
          display: 'none',
        },
        '&[data-density="compact"] [data-slot="field-value"]': {
          WebkitLineClamp: 1,
        },
        '@media (prefers-reduced-motion: reduce)': {
          '&, & *': {
            scrollBehavior: 'auto !important',
            transitionDuration: '0.01ms !important',
            animationDuration: '0.01ms !important',
          },
        },
      }}
    >
      <Typography id={descriptionId} sx={VISUALLY_HIDDEN_SX}>
        Use Left and Right arrows, or Shift + wheel, to move across fields.
      </Typography>

      <TableContainer
        aria-describedby={descriptionId}
        aria-label={accessibleLabel}
        component={Box}
        data-testid="horizontal-grid-scroll-region"
        onKeyDown={handleKeyDown}
        ref={scrollRegionRef}
        role="region"
        tabIndex={0}
        sx={{
          minHeight: 0,
          flex: 1,
          overflow: 'auto',
          overscrollBehavior: 'contain',
          scrollbarWidth: 'thin',
          scrollBehavior: reducedMotion ? 'auto' : 'smooth',
          '&:focus-visible': {
            outline: `2px solid ${theme.palette.primary.main}`,
            outlineOffset: -2,
          },
        }}
      >
        <Table
          data-testid="horizontal-grid-table"
          size="small"
          sx={{
            width: '100%',
            minWidth: tableMinWidth,
            tableLayout: 'fixed',
            borderCollapse: 'separate',
            borderSpacing: 0,
          }}
        >
          <caption
            style={{
              position: 'absolute',
              width: 1,
              height: 1,
              padding: 0,
              margin: -1,
              overflow: 'hidden',
              clip: 'rect(0, 0, 0, 0)',
              whiteSpace: 'nowrap',
              border: 0,
            }}
          >
            {caption}
          </caption>
          <colgroup>
            <col style={{ width: CONTEXT_COLUMN_WIDTH }} />
            {displayColumns.map((column) => (
              <col key={column.key} style={{ minWidth: FIELD_COLUMN_WIDTH }} />
            ))}
            <col style={{ width: ACTION_COLUMN_WIDTH }} />
          </colgroup>
          <TableHead>
            <TableRow>
              <TableCell
                data-column-key={contextColumn.key}
                data-sticky="left"
                scope="col"
                sx={{
                  ...stickyCellSx('left', 0, true, activePinnedColumnKeys.length === 0),
                  top: 0,
                  height: 36,
                  minWidth: CONTEXT_COLUMN_WIDTH,
                  px: '10px',
                  py: '7px',
                  borderRight: `1px solid ${theme.palette.divider}`,
                  borderBottom: `1px solid ${theme.palette.divider}`,
                }}
              >
                <Stack direction="row" spacing={0.75} sx={{ alignItems: 'center', justifyContent: 'space-between' }}>
                  <Typography
                    noWrap
                    sx={{
                      fontSize: '0.6875rem',
                      fontWeight: 600,
                      color: 'text.secondary',
                      letterSpacing: '0.02em',
                    }}
                  >
                    {contextColumn.label}
                  </Typography>
                  <IconButton
                    aria-label={`${contextColumn.label} is always pinned`}
                    aria-pressed="true"
                    onClick={() => setAnnouncement(
                      `${contextColumn.label} stays pinned so source context remains visible`,
                    )}
                    size="small"
                    title={`${contextColumn.label} stays pinned so source context remains visible`}
                    sx={{
                      borderRadius: '4px',
                      color: 'primary.main',
                      backgroundColor: alpha(theme.palette.primary.main, 0.1),
                      height: 20,
                      width: 20,
                      p: 0,
                      '& svg': { fontSize: 12 },
                    }}
                  >
                    <PushPinRoundedIcon />
                  </IconButton>
                </Stack>
              </TableCell>

              {displayColumns.map((column) => {
                const pinnedIndex = activePinnedColumnKeys.indexOf(column.key)
                const isPinned = pinnedIndex >= 0
                const isLastPinned = isPinned && pinnedIndex === activePinnedColumnKeys.length - 1

                return (
                  <TableCell
                    data-column-key={column.key}
                    data-needs-attention={column.needsAttention ? 'true' : undefined}
                    data-pinned={isPinned ? 'true' : 'false'}
                    key={column.key}
                    scope="col"
                    sx={{
                      ...(isPinned
                        ? stickyCellSx(
                            'left',
                            CONTEXT_COLUMN_WIDTH + pinnedIndex * FIELD_COLUMN_WIDTH,
                            true,
                            isLastPinned,
                          )
                        : {
                            position: 'sticky' as const,
                            backgroundColor: headerColor,
                            zIndex: 6,
                          }),
                      top: 0,
                      height: 36,
                      minWidth: FIELD_COLUMN_WIDTH,
                      px: '10px',
                      py: '7px',
                      borderTop: column.needsAttention
                        ? `2px solid ${theme.palette.warning.main}`
                        : undefined,
                      borderRight: `1px solid ${theme.palette.divider}`,
                      borderBottom: `1px solid ${theme.palette.divider}`,
                      '&:hover .grid-col-pin-btn, &:focus-within .grid-col-pin-btn': {
                        opacity: 1,
                      },
                    }}
                  >
                    <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center', justifyContent: 'space-between' }}>
                      <Box sx={{ minWidth: 0 }}>
                        <Typography
                          noWrap
                          sx={{
                            fontSize: '0.6875rem',
                            fontWeight: 600,
                            color: 'text.secondary',
                            letterSpacing: '0.02em',
                          }}
                        >
                          {column.label}
                        </Typography>
                        {column.needsAttention ? (
                          <Typography
                            data-slot="column-needs-attention"
                            noWrap
                            title="Shown because a visible record has a validation issue on this field"
                            sx={{
                              color: theme.palette.mode === 'dark'
                                ? theme.palette.warning.light
                                : '#8a5b0d',
                              display: 'block',
                              fontSize: '0.6875rem',
                              fontWeight: 500,
                              lineHeight: 1.2,
                            }}
                          >
                            Needs attention
                          </Typography>
                        ) : null}
                      </Box>
                      <IconButton
                        aria-label={`${isPinned ? 'Unpin' : 'Pin'} ${column.label} column`}
                        aria-pressed={isPinned}
                        className="grid-col-pin-btn"
                        onClick={() => togglePin(column)}
                        size="small"
                        sx={{
                          borderRadius: '4px',
                          backgroundColor: isPinned
                            ? alpha(theme.palette.primary.main, 0.14)
                            : 'transparent',
                          color: isPinned ? 'primary.main' : 'text.secondary',
                          opacity: isPinned ? 1 : 0.35,
                          flexShrink: 0,
                          height: 20,
                          width: 20,
                          p: 0,
                          transition: 'opacity 140ms ease, background-color 140ms ease',
                          '& svg': { fontSize: 12 },
                          '&:hover': {
                            opacity: 1,
                            backgroundColor: alpha(theme.palette.primary.main, 0.12),
                            color: 'primary.main',
                          },
                        }}
                      >
                        {isPinned ? (
                          <PushPinRoundedIcon fontSize="small" />
                        ) : (
                          <PushPinOutlinedIcon fontSize="small" />
                        )}
                      </IconButton>
                    </Stack>
                  </TableCell>
                )
              })}

              <TableCell
                align="right"
                data-sticky="right"
                scope="col"
                sx={{
                  ...stickyCellSx('right', 0, true),
                  top: 0,
                  height: 36,
                  minWidth: ACTION_COLUMN_WIDTH,
                  px: '10px',
                  py: '7px',
                  borderBottom: `1px solid ${theme.palette.divider}`,
                }}
              >
                <Typography
                  sx={{
                    fontSize: '0.6875rem',
                    fontWeight: 600,
                    color: 'text.secondary',
                    letterSpacing: '0.02em',
                  }}
                >
                  {rowActionsLabel}
                </Typography>
              </TableCell>
            </TableRow>
          </TableHead>

          <TableBody>
            {model.rows.length === 0 ? (
              <TableRow>
                <TableCell
                  align="center"
                  colSpan={displayColumns.length + 2}
                  sx={{ py: 5, color: 'text.secondary', borderBottom: 0 }}
                >
                  {emptyState ?? 'No curation rows'}
                </TableCell>
              </TableRow>
            ) : (
              model.rows.map((row) => {
                const cellsByColumnKey = new Map(row.cells.map((cell) => [cell.columnKey, cell]))
                const isSelected = row.candidateId === selectedCandidateId
                const status = row.contextCell.value.candidateStatus
                const isRejected = status === 'rejected'
                const rowBg = isSelected ? selectedRowBg : surfaceColor
                const rowHoverBg = isSelected ? selectedRowBg : hoverRowBg
                const statusAccentColor = status === 'accepted'
                  ? theme.palette.success.main
                  : isRejected
                    ? theme.palette.error.main
                    : null

                return (
                  <TableRow
                    aria-selected={isSelected}
                    data-candidate-id={row.candidateId}
                    data-candidate-status={status}
                    data-selected={isSelected ? 'true' : 'false'}
                    key={row.candidateId}
                    onClick={() => onSelectCandidate?.(row.candidateId)}
                    sx={{
                      backgroundColor: rowBg,
                      cursor: onSelectCandidate ? 'pointer' : undefined,
                      transition: reducedMotion
                        ? 'none'
                        : 'background-color 140ms ease',
                      '&:hover, &:hover > th, &:hover > td': {
                        backgroundColor: rowHoverBg,
                      },
                    }}
                  >
                    <TableCell
                      component="th"
                      data-column-key={contextColumn.key}
                      data-sticky="left"
                      scope="row"
                      sx={{
                        ...stickyCellSx(
                          'left',
                          0,
                          false,
                          activePinnedColumnKeys.length === 0,
                          rowBg,
                        ),
                        boxShadow: statusAccentColor
                          ? `inset 3px 0 0 ${statusAccentColor}${activePinnedColumnKeys.length === 0 ? `, 2px 0 6px ${alpha(theme.palette.common.black, theme.palette.mode === 'dark' ? 0.24 : 0.08)}` : ''}`
                          : activePinnedColumnKeys.length === 0
                            ? `2px 0 6px ${alpha(theme.palette.common.black, theme.palette.mode === 'dark' ? 0.24 : 0.08)}`
                            : undefined,
                        minWidth: CONTEXT_COLUMN_WIDTH,
                        p: 0,
                        borderRight: `1px solid ${theme.palette.divider}`,
                        borderBottom: `1px solid ${theme.palette.divider}`,
                        verticalAlign: 'middle',
                      }}
                    >
                      <Box sx={{ opacity: isRejected ? 0.65 : 1 }}>
                        {renderContextCell({ cell: row.contextCell, row })}
                      </Box>
                    </TableCell>

                    {displayColumns.map((column) => {
                      const cell = cellsByColumnKey.get(column.key)
                      if (!cell) {
                        throw new Error(`Horizontal grid row is missing cell for column ${column.key}`)
                      }

                      const pinnedIndex = activePinnedColumnKeys.indexOf(column.key)
                      const isPinned = pinnedIndex >= 0
                      const isLastPinned =
                        isPinned && pinnedIndex === activePinnedColumnKeys.length - 1
                      const renderArgs = { cell, column, row }

                      return (
                        <TableCell
                          data-column-key={column.key}
                          data-has-field={cell.hasField ? 'true' : 'false'}
                          data-pinned={isPinned ? 'true' : 'false'}
                          key={column.key}
                          sx={{
                            ...(isPinned
                              ? stickyCellSx(
                                  'left',
                                  CONTEXT_COLUMN_WIDTH + pinnedIndex * FIELD_COLUMN_WIDTH,
                                  false,
                                  isLastPinned,
                                  rowBg,
                                )
                              : {}),
                            minWidth: FIELD_COLUMN_WIDTH,
                            p: 0,
                            borderRight: `1px solid ${theme.palette.divider}`,
                            borderBottom: `1px solid ${theme.palette.divider}`,
                            verticalAlign: 'middle',
                            '&:focus-within': {
                              outline: `2px solid ${theme.palette.primary.main}`,
                              outlineOffset: -2,
                            },
                            '&:hover [data-slot="cell-actions"], &:focus-within [data-slot="cell-actions"]': {
                              opacity: 1,
                            },
                          }}
                        >
                          <Box
                            data-field-state={cell.state ?? 'neutral'}
                            sx={{
                              color: cell.state === null ? 'text.secondary' : 'text.primary',
                              px: '10px',
                              py: density === 'compact' ? '6px' : '9px',
                              position: 'relative',
                              textAlign: 'left',
                            }}
                          >
                            <Box sx={{ opacity: isRejected ? 0.65 : 1 }}>
                              {renderFieldCell(renderArgs)}
                            </Box>
                            {renderCellActions ? (
                              <Box
                                data-slot="cell-actions"
                                sx={{
                                  top: 4,
                                  right: 4,
                                  position: 'absolute',
                                  zIndex: 3,
                                  opacity: 0,
                                  transition: reducedMotion ? 'none' : 'opacity 140ms ease',
                                }}
                              >
                                {renderCellActions(renderArgs)}
                              </Box>
                            ) : null}
                          </Box>
                        </TableCell>
                      )
                    })}

                    <TableCell
                      align="right"
                      data-slot="row-actions"
                      data-sticky="right"
                      onClick={(event) => event.stopPropagation()}
                      sx={{
                        ...stickyCellSx('right', 0, false, false, rowBg),
                        minWidth: ACTION_COLUMN_WIDTH,
                        px: '10px',
                        py: '4px',
                        borderBottom: `1px solid ${theme.palette.divider}`,
                        verticalAlign: 'middle',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {renderRowActions ? renderRowActions(row) : null}
                    </TableCell>
                  </TableRow>
                )
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      {/* Slim Footer Bar (~30px) */}
      {hideFooter ? (
        <Box data-testid="horizontal-grid-selected-record" sx={VISUALLY_HIDDEN_SX}>
          {selectedRow ? (
            <>{selectedRow.contextCell.value.identityLabel} selected</>
          ) : 'Select a record to inspect its evidence'}
        </Box>
      ) : (
        <Box
          component="footer"
          sx={{
            minHeight: 30,
            px: 1.75,
            py: 0.5,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 1.25,
            borderTop: `1px solid ${theme.palette.divider}`,
            backgroundColor: headerColor,
            fontSize: '0.6875rem',
            color: 'text.secondary',
            flexShrink: 0,
          }}
        >
          {footerSlot ? (
            <>
              {footerSlot}
              <Box data-testid="horizontal-grid-selected-record" sx={VISUALLY_HIDDEN_SX}>
                {selectedRow ? (
                  <>{selectedRow.contextCell.value.identityLabel} selected</>
                ) : 'Select a record to inspect its evidence'}
              </Box>
            </>
          ) : (
            <>
              <Typography
                data-testid="horizontal-grid-selected-record"
                sx={{ fontSize: '0.6875rem', color: 'text.secondary' }}
              >
                {selectedRow ? (
                  <><strong>{selectedRow.contextCell.value.identityLabel}</strong> selected</>
                ) : 'Select a record to inspect its evidence'}
              </Typography>
              <Typography sx={{ fontSize: '0.6875rem', color: 'text.secondary' }}>
                Shift + scroll across fields
              </Typography>
            </>
          )}
        </Box>
      )}

      <Box
        aria-atomic="true"
        aria-live="polite"
        role="status"
        sx={VISUALLY_HIDDEN_SX}
      >
        {announcement}
      </Box>
    </Box>
  )
}
