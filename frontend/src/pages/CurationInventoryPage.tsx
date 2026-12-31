import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded'
import {
  Alert,
  Box,
  Button,
  LinearProgress,
  Paper,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate, useNavigationType, useSearchParams } from 'react-router-dom'

import { tactileButtonSx } from '@/components/common/buttonStyles'
import {
  CurationInventoryFilterBar,
  CurationInventoryTable,
  QueueNavigationButton,
  SavedViewSelector,
  useCurationInventory,
  type InventoryViewMode,
} from '../features/curation/inventory'
import { formatNumber } from '../features/curation/inventory/inventoryPresentation'
import { isInventoryPageClampState } from '../features/curation/inventory/useCurationInventory'
import type { QueueNavigationNotice } from '../features/curation/inventory/QueueNavigationButton'
import {
  buildCurationQueueNavigationState,
  clearCurationInventoryReturnSnapshot,
  type CurationInventoryReturnState,
  readCurationInventoryBackState,
  readCurationInventoryReturnSnapshot,
  saveCurationInventoryReturnSnapshot,
} from '../features/curation/services/curationQueueNavigationService'

function resolveInventoryRestoreCandidate(
  locationState: unknown,
  navigationType: ReturnType<typeof useNavigationType>,
  currentInventoryHref: string,
): CurationInventoryReturnState | null {
  if (navigationType === 'POP') {
    return readCurationInventoryReturnSnapshot(currentInventoryHref)
  }
  const fromLocationState = readCurationInventoryBackState(locationState)
  if (fromLocationState && fromLocationState.href === currentInventoryHref) {
    return fromLocationState
  }
  return null
}

function buildHrefWithDisplayedPage(
  currentSearch: string,
  displayedPage: number | undefined,
): string {
  if (!displayedPage || !Number.isInteger(displayedPage) || displayedPage < 1) {
    return `/curation${currentSearch}`
  }
  const params = new URLSearchParams(currentSearch)
  if (displayedPage <= 1) {
    params.delete('page')
  } else {
    params.set('page', String(displayedPage))
  }
  const nextSearch = params.toString()
  return nextSearch ? `/curation?${nextSearch}` : '/curation'
}

export default function CurationInventoryPage() {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'
  const location = useLocation()
  const navigationType = useNavigationType()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const inventory = useCurationInventory()
  const scrollContainerRef = useRef<HTMLDivElement | null>(null)
  const viewMode: InventoryViewMode = searchParams.get('view') === 'flow_runs' ? 'flow_runs' : 'sessions'
  const currentInventoryHref = `/curation${location.search}`

  const [pendingRestore, setPendingRestore] = useState<CurationInventoryReturnState | null>(() => (
    resolveInventoryRestoreCandidate(location.state, navigationType, currentInventoryHref)
  ))
  const initializedLocationKeyRef = useRef<string>(location.key)
  const activeFlowRunRef = useRef<{ flowRunId: string; page: number } | null>(null)
  const [flowRunRestoreReady, setFlowRunRestoreReady] = useState(false)

  const cancelPendingRestore = useCallback(() => {
    clearCurationInventoryReturnSnapshot()
    setPendingRestore(null)
    setFlowRunRestoreReady(false)
  }, [])

  useEffect(() => {
    if (viewMode !== 'flow_runs') {
      activeFlowRunRef.current = null
    }
  }, [viewMode])

  useEffect(() => {
    if (initializedLocationKeyRef.current === location.key) {
      return
    }
    initializedLocationKeyRef.current = location.key
    if (navigationType === 'REPLACE' && isInventoryPageClampState(location.state)) {
      return
    }
    setPendingRestore(
      resolveInventoryRestoreCandidate(location.state, navigationType, currentInventoryHref),
    )
    setFlowRunRestoreReady(false)
  }, [currentInventoryHref, location.key, location.state, navigationType])

  useEffect(() => {
    clearCurationInventoryReturnSnapshot()
  }, [location.key])

  const restoredFlowRun = useMemo(() => {
    if (viewMode !== 'flow_runs' || !pendingRestore?.expandedFlowRunId) {
      return null
    }
    return {
      flowRunId: pendingRestore.expandedFlowRunId,
      page: pendingRestore.flowRunPage ?? 1,
    }
  }, [pendingRestore, viewMode])

  const handleFlowRunRestoreReady = useCallback(() => {
    setFlowRunRestoreReady(true)
  }, [])

  const handleFlowRunExpansionChange = useCallback(
    (flowRunId: string, expanded: boolean, page: number) => {
      if (expanded) {
        activeFlowRunRef.current = { flowRunId, page }
      } else if (activeFlowRunRef.current?.flowRunId === flowRunId) {
        activeFlowRunRef.current = null
      }
    },
    [],
  )

  useEffect(() => {
    if (!pendingRestore) {
      return
    }

    const isReady = viewMode === 'flow_runs'
      ? flowRunRestoreReady
      : !inventory.listQuery.isLoading
        && !inventory.listQuery.isPlaceholderData
        && !inventory.isPageClamping

    if (!isReady) {
      return
    }

    const targetScrollTop = pendingRestore.scrollTop
    const frameId = window.requestAnimationFrame(() => {
      if (scrollContainerRef.current) {
        scrollContainerRef.current.scrollTop = targetScrollTop
      }
      setPendingRestore(null)
      setFlowRunRestoreReady(false)
    })

    return () => {
      window.cancelAnimationFrame(frameId)
    }
  }, [
    flowRunRestoreReady,
    inventory.isPageClamping,
    inventory.listQuery.data,
    inventory.listQuery.isLoading,
    inventory.listQuery.isPlaceholderData,
    pendingRestore,
    viewMode,
  ])

  const buildCurrentInventoryReturn = useCallback(
    (options?: {
      flowRunId?: string
      flowRunPage?: number
    }): CurationInventoryReturnState => {
      const returnHref = viewMode === 'sessions'
        && inventory.listQuery.isPlaceholderData
        && inventory.pageInfo?.page
        ? buildHrefWithDisplayedPage(location.search, inventory.pageInfo.page)
        : currentInventoryHref
      const effectiveFlowRunId = viewMode === 'flow_runs'
        ? (options?.flowRunId ?? activeFlowRunRef.current?.flowRunId ?? null)
        : null
      const effectiveFlowRunPage = viewMode === 'flow_runs' && effectiveFlowRunId
        ? (
            options?.flowRunId
              ? (options.flowRunPage ?? 1)
              : (activeFlowRunRef.current?.page ?? 1)
          )
        : null

      return {
        href: returnHref,
        scrollTop: scrollContainerRef.current?.scrollTop ?? 0,
        expandedFlowRunId: effectiveFlowRunId,
        flowRunPage: effectiveFlowRunPage,
      }
    },
    [
      currentInventoryHref,
      inventory.listQuery.isPlaceholderData,
      inventory.pageInfo?.page,
      location.search,
      viewMode,
    ],
  )

  const setViewMode = useCallback((nextMode: InventoryViewMode) => {
    cancelPendingRestore()
    setSearchParams(
      (previousParams) => {
        const nextParams = new URLSearchParams(previousParams)
        if (nextMode === 'flow_runs') {
          nextParams.set('view', 'flow_runs')
        } else {
          nextParams.delete('view')
        }
        return nextParams
      },
      { replace: true },
    )
  }, [cancelPendingRestore, setSearchParams])
  const [queueNotice, setQueueNotice] = useState<QueueNavigationNotice | null>(null)
  const [savedViewError, setSavedViewError] = useState<string | null>(null)

  const handleSelectAdapterKey = useCallback(
    (adapterKey: string | null) => {
      if (!adapterKey) {
        inventory.clearAdapterKeys()
        return
      }
      inventory.setAdapterKeys([adapterKey])
    },
    [inventory],
  )

  const queueRequest = useMemo(
    () => ({
      filters: inventory.filters,
      sort_by: inventory.sortBy,
      sort_direction: inventory.sortDirection,
    }),
    [inventory.filters, inventory.sortBy, inventory.sortDirection],
  )

  const sessionErrorMessage = inventory.listQuery.error instanceof Error
    ? inventory.listQuery.error.message
    : undefined
  const statsErrorMessage = inventory.statsQuery.error instanceof Error
    ? inventory.statsQuery.error.message
    : undefined

  const stats = inventory.statsQuery.data?.stats
  const activeNotice = queueNotice
    ?? (savedViewError ? { severity: 'warning' as const, message: savedViewError } : null)

  return (
    <Box
      data-testid="curation-inventory-scroll-container"
      ref={scrollContainerRef}
      sx={{
        flex: 1,
        minHeight: 0,
        overflow: 'auto',
        px: { xs: 1.5, md: 2.5 },
        py: 2,
      }}
    >
      <Paper
        variant="outlined"
        sx={{
          overflow: 'hidden',
          borderRadius: 2,
          backgroundColor: 'background.paper',
        }}
      >
        {/* Row 1: Compact 54px Top Header Bar */}
        <Box
          component="header"
          data-testid="curation-inventory-header"
          sx={{
            minHeight: 54,
            px: 2,
            py: 1,
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            columnGap: 2,
            rowGap: 1,
            borderBottom: '1px solid',
            borderBottomColor: 'divider',
            backgroundColor: 'background.paper',
          }}
        >
          {/* Left: Compact page title + quiet borderless metadata summary */}
          <Stack
            direction="row"
            spacing={1.5}
            useFlexGap
            sx={{
              alignItems: 'center',
              flexWrap: 'wrap',
              minWidth: 0,
            }}
          >
            <Typography
              component="h1"
              sx={{
                fontSize: '1.0625rem',
                fontWeight: 700,
                lineHeight: 1.25,
                color: 'text.primary',
                whiteSpace: 'nowrap',
              }}
            >
              Curation Queue
            </Typography>

            <Box
              data-testid="curation-inventory-summary"
              sx={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 0.75,
                flexWrap: 'wrap',
              }}
            >
              {statsErrorMessage ? (
                <>
                  <Typography
                    component="span"
                    sx={{
                      fontSize: '0.75rem',
                      color: isDark ? 'warning.light' : 'warning.dark',
                    }}
                  >
                    Stats unavailable
                  </Typography>
                  <Button
                    onClick={() => {
                      void inventory.statsQuery.refetch()
                    }}
                    size="small"
                    startIcon={<RefreshRoundedIcon sx={{ fontSize: 16 }} />}
                    sx={tactileButtonSx}
                    variant="outlined"
                  >
                    Retry stats
                  </Button>
                </>
              ) : stats ? (
                <Typography
                  component="span"
                  sx={{
                    fontSize: '0.75rem',
                    color: 'text.secondary',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {`${formatNumber(stats.total_sessions)} ${stats.total_sessions === 1 ? 'session' : 'sessions'} · ${formatNumber(stats.submitted_last_7_days)} submitted this week`}
                </Typography>
              ) : inventory.statsQuery.isFetching ? (
                <Skeleton
                  data-testid="curation-inventory-summary-skeleton"
                  height={18}
                  variant="text"
                  width={168}
                />
              ) : null}
            </Box>
          </Stack>

          {/* Right: Inline Saved Views + Sessions/Flow runs switch + 1 Primary CTA */}
          <Stack
            direction="row"
            spacing={1}
            useFlexGap
            sx={{
              alignItems: 'center',
              flexWrap: 'wrap',
              justifyContent: 'flex-end',
            }}
          >
            <SavedViewSelector
              filters={inventory.filters}
              onApplyView={(savedView) => {
                cancelPendingRestore()
                inventory.applySavedView(savedView)
              }}
              onClearSelection={inventory.clearSavedViewSelection}
              onErrorChange={setSavedViewError}
              selectedViewId={inventory.savedViewId}
              sortBy={inventory.sortBy}
              sortDirection={inventory.sortDirection}
            />

            <ToggleButtonGroup
              aria-label="Queue view mode"
              exclusive
              onChange={(_event, nextMode: InventoryViewMode | null) => {
                if (nextMode) {
                  setViewMode(nextMode)
                }
              }}
              size="small"
              sx={{
                height: 30,
                backgroundColor: isDark
                  ? alpha(theme.palette.common.white, 0.04)
                  : alpha(theme.palette.text.primary, 0.03),
                borderRadius: '6px',
                '& .MuiToggleButton-root': {
                  height: 30,
                  px: 1.25,
                  py: 0,
                  fontSize: '0.75rem',
                  fontWeight: 500,
                  textTransform: 'none',
                  borderColor: theme.palette.divider,
                  color: theme.palette.text.secondary,
                  whiteSpace: 'nowrap',
                  '&.Mui-selected': {
                    backgroundColor: alpha(theme.palette.primary.main, isDark ? 0.2 : 0.12),
                    color: isDark ? theme.palette.primary.light : theme.palette.primary.dark,
                    fontWeight: 600,
                    '&:hover': {
                      backgroundColor: alpha(theme.palette.primary.main, isDark ? 0.26 : 0.16),
                    },
                  },
                  '&:focus-visible': {
                    outline: `2px solid ${theme.palette.primary.main}`,
                    outlineOffset: -2,
                    zIndex: 1,
                  },
                },
              }}
              value={viewMode}
            >
              <ToggleButton value="sessions">Sessions</ToggleButton>
              <ToggleButton value="flow_runs">Flow runs</ToggleButton>
            </ToggleButtonGroup>

            <QueueNavigationButton
              getInventoryReturn={() => buildCurrentInventoryReturn()}
              onStatusNotice={setQueueNotice}
              request={queueRequest}
            />
          </Stack>
        </Box>

        {/* Row 2: Compact 42px Unified Filter Bar */}
        <CurationInventoryFilterBar
          adapterKeys={inventory.adapterKeys}
          adapterOptions={inventory.adapterOptions}
          flowRunId={inventory.flowRunId}
          flowRunLabel={inventory.flowRunLabel}
          hasActiveFilters={inventory.hasActiveFilters}
          isRefreshing={inventory.listQuery.isFetching || inventory.statsQuery.isFetching}
          onClearAllFilters={() => {
            cancelPendingRestore()
            inventory.clearAllFilters()
          }}
          onClearFlowRun={() => {
            cancelPendingRestore()
            inventory.clearFlowRunId()
          }}
          onClearStatuses={() => {
            cancelPendingRestore()
            inventory.clearStatuses()
          }}
          onSearchChange={(nextValue) => {
            cancelPendingRestore()
            inventory.handleSearchChange(nextValue)
          }}
          onSelectAdapterKey={(adapterKey) => {
            cancelPendingRestore()
            handleSelectAdapterKey(adapterKey)
          }}
          onToggleStatus={(status) => {
            cancelPendingRestore()
            inventory.toggleStatus(status)
          }}
          searchInput={inventory.searchInput}
          stats={stats}
          statuses={inventory.statuses}
        />

        {/* Unified auto-hidden notice strip for queue navigation / saved view notices */}
        {activeNotice && (
          <Alert
            onClose={() => {
              if (queueNotice) {
                setQueueNotice(null)
              } else {
                setSavedViewError(null)
              }
            }}
            severity={activeNotice.severity}
            sx={{
              borderRadius: 0,
              borderBottom: '1px solid',
              borderBottomColor: 'divider',
              py: 0.25,
            }}
          >
            {activeNotice.message}
          </Alert>
        )}

        {/* Streamlined 6-column table */}
        <Box sx={{ position: 'relative' }}>
          {inventory.listQuery.isLoading && (
            <LinearProgress
              sx={{
                position: 'absolute',
                top: 0,
                left: 0,
                right: 0,
                height: 2,
                zIndex: 1,
              }}
            />
          )}
          <CurationInventoryTable
            errorMessage={sessionErrorMessage}
            filters={inventory.filters}
            hasActiveFilters={inventory.hasActiveFilters}
            hasPendingRestore={Boolean(pendingRestore)}
            initialExpandedFlowRunId={restoredFlowRun?.flowRunId ?? null}
            initialFlowRunPage={restoredFlowRun?.page ?? null}
            isLoading={inventory.listQuery.isLoading}
            isRefreshing={inventory.listQuery.isFetching}
            onClearFilters={() => {
              cancelPendingRestore()
              inventory.clearAllFilters()
            }}
            onFlowRunExpansionChange={handleFlowRunExpansionChange}
            onFlowRunInteraction={cancelPendingRestore}
            onFlowRunRestoreReady={handleFlowRunRestoreReady}
            onPageChange={(nextPage) => {
              cancelPendingRestore()
              inventory.handlePageChange(nextPage)
            }}
            onPageSizeChange={(nextPageSize) => {
              cancelPendingRestore()
              inventory.handlePageSizeChange(nextPageSize)
            }}
            onRetry={() => {
              void inventory.listQuery.refetch()
              void inventory.statsQuery.refetch()
            }}
            onRowClick={(sessionId, options) => {
              const scopedFlowRunId = options?.flowRunId ?? inventory.filters.flow_run_id ?? null
              const effectiveQueueRequest = options?.flowRunId
                ? {
                    ...queueRequest,
                    filters: {
                      ...queueRequest.filters,
                      flow_run_id: options.flowRunId,
                    },
                  }
                : queueRequest
              const inventoryReturn = buildCurrentInventoryReturn({
                flowRunId: options?.flowRunId,
                flowRunPage: options?.flowRunPage,
              })
              saveCurationInventoryReturnSnapshot(inventoryReturn)
              const targetPath = scopedFlowRunId
                ? `/curation/${sessionId}?flow_run_id=${encodeURIComponent(scopedFlowRunId)}`
                : `/curation/${sessionId}`
              navigate(targetPath, {
                state: buildCurationQueueNavigationState(
                  effectiveQueueRequest,
                  null,
                  inventoryReturn,
                ),
              })
            }}
            onSortChange={(field) => {
              cancelPendingRestore()
              inventory.handleSortChange(field)
            }}
            pageInfo={inventory.pageInfo}
            pageSize={inventory.pageSize}
            sessions={inventory.listQuery.data?.sessions ?? []}
            sortBy={inventory.sortBy}
            sortDirection={inventory.sortDirection}
            viewMode={viewMode}
          />
        </Box>
      </Paper>
    </Box>
  )
}
