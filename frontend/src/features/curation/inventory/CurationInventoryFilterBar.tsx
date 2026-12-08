import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import SearchRoundedIcon from '@mui/icons-material/SearchRounded'
import {
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  FormControl,
  IconButton,
  InputBase,
  Select,
  Stack,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import { tactileButtonSx } from '@/components/common/buttonStyles'
import type {
  CurationSessionStats,
  CurationSessionStatus,
} from '../types'
import {
  formatNumber,
  getStatusCount,
  getStatusLabel,
  getStatusVisualTokens,
  STATUS_FILTER_ORDER,
  type InventoryFilterOption,
} from './inventoryPresentation'

const MULTI_ADAPTER_SENTINEL = '__multiple_adapters__'

export interface CurationInventoryFilterBarProps {
  statuses: CurationSessionStatus[]
  adapterKeys: string[]
  flowRunId?: string | null
  flowRunLabel?: string | null
  searchInput: string
  adapterOptions: InventoryFilterOption[]
  stats?: CurationSessionStats
  isRefreshing: boolean
  onToggleStatus: (status: CurationSessionStatus) => void
  onClearStatuses: () => void
  onSelectAdapterKey: (adapterKey: string | null) => void
  onClearFlowRun?: () => void
  onSearchChange: (value: string) => void
  onClearAllFilters: () => void
  hasActiveFilters: boolean
}

export default function CurationInventoryFilterBar({
  statuses,
  adapterKeys,
  flowRunId = null,
  flowRunLabel = null,
  searchInput,
  adapterOptions,
  stats,
  isRefreshing,
  onToggleStatus,
  onClearStatuses,
  onSelectAdapterKey,
  onClearFlowRun,
  onSearchChange,
  onClearAllFilters,
  hasActiveFilters,
}: CurationInventoryFilterBarProps) {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'

  const visibleStatuses = STATUS_FILTER_ORDER.filter(
    (status) =>
      status !== 'paused' ||
      (stats?.paused_sessions ?? 0) > 0 ||
      statuses.includes('paused')
  )

  const adapterSelectValue =
    adapterKeys.length === 0
      ? ''
      : adapterKeys.length === 1
        ? adapterKeys[0]
        : MULTI_ADAPTER_SENTINEL

  const allSelected = statuses.length === 0
  const activeTabColor = isDark ? theme.palette.primary.light : theme.palette.primary.dark

  return (
    <Box
      data-testid="curation-inventory-filter-bar"
      sx={{
        minHeight: 42,
        px: 2,
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        justifyContent: 'space-between',
        columnGap: 2,
        rowGap: 0.75,
        borderBottom: '1px solid',
        borderBottomColor: 'divider',
        backgroundColor: isDark
          ? alpha(theme.palette.common.white, 0.025)
          : alpha(theme.palette.primary.main, 0.025),
      }}
    >
      {/* Left: Interactive underlined status filter tabs carrying live counts */}
      <Box
        aria-label="Filter sessions by status"
        role="group"
        sx={{
          display: 'flex',
          alignItems: 'stretch',
          alignSelf: 'stretch',
          flexWrap: 'wrap',
          columnGap: 1.5,
          rowGap: 0.25,
          minHeight: 42,
        }}
      >
        <ButtonBase
          aria-pressed={allSelected}
          onClick={onClearStatuses}
          sx={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 0.625,
            minHeight: 42,
            px: 0.25,
            fontSize: '0.75rem',
            fontWeight: allSelected ? 600 : 500,
            color: allSelected ? activeTabColor : 'text.secondary',
            borderBottom: '2px solid',
            borderBottomColor: allSelected ? 'primary.main' : 'transparent',
            whiteSpace: 'nowrap',
            transition: 'color 150ms ease, border-color 150ms ease',
            '&:hover': {
              color: allSelected ? activeTabColor : 'text.primary',
            },
            '&:focus-visible': {
              outline: `2px solid ${theme.palette.primary.main}`,
              outlineOffset: -2,
            },
          }}
        >
          <span>All</span>
          {typeof stats?.total_sessions === 'number' && (
            <Box
              component="span"
              sx={{
                fontFamily: theme.typography.monoFontFamily,
                fontSize: '0.6875rem',
                fontWeight: 500,
                lineHeight: 1.3,
                px: 0.625,
                py: 0.125,
                borderRadius: 999,
                backgroundColor: allSelected
                  ? alpha(theme.palette.primary.main, isDark ? 0.2 : 0.12)
                  : alpha(theme.palette.text.primary, isDark ? 0.08 : 0.06),
                color: allSelected
                  ? (isDark ? theme.palette.primary.light : theme.palette.primary.dark)
                  : 'text.secondary',
              }}
            >
              {formatNumber(stats.total_sessions)}
            </Box>
          )}
        </ButtonBase>

        {visibleStatuses.map((status) => {
          const selected = statuses.includes(status)
          const count = getStatusCount(status, stats)
          const statusTokens = getStatusVisualTokens(theme, status)

          return (
            <ButtonBase
              aria-pressed={selected}
              key={status}
              onClick={() => onToggleStatus(status)}
              sx={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 0.625,
                minHeight: 42,
                px: 0.25,
                fontSize: '0.75rem',
                fontWeight: selected ? 600 : 500,
                color: selected ? activeTabColor : 'text.secondary',
                borderBottom: '2px solid',
                borderBottomColor: selected ? 'primary.main' : 'transparent',
                whiteSpace: 'nowrap',
                transition: 'color 150ms ease, border-color 150ms ease',
                '&:hover': {
                  color: selected ? activeTabColor : 'text.primary',
                },
                '&:focus-visible': {
                  outline: `2px solid ${theme.palette.primary.main}`,
                  outlineOffset: -2,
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
                  backgroundColor: statusTokens.dotColor,
                  flexShrink: 0,
                }}
              />
              <span>{getStatusLabel(status)}</span>
              {typeof count === 'number' && (
                <Box
                  component="span"
                  sx={{
                    fontFamily: theme.typography.monoFontFamily,
                    fontSize: '0.6875rem',
                    fontWeight: 500,
                    lineHeight: 1.3,
                    px: 0.625,
                    py: 0.125,
                    borderRadius: 999,
                    backgroundColor: selected
                      ? alpha(theme.palette.primary.main, isDark ? 0.2 : 0.12)
                      : alpha(theme.palette.text.primary, isDark ? 0.08 : 0.06),
                    color: selected
                      ? (isDark ? theme.palette.primary.light : theme.palette.primary.dark)
                      : 'text.secondary',
                  }}
                >
                  {formatNumber(count)}
                </Box>
              )}
            </ButtonBase>
          )
        })}
      </Box>

      {/* Right: Adapter picker + compact search + Clear filters + subtle refresh spinner */}
      <Stack
        direction="row"
        spacing={1}
        useFlexGap
        sx={{
          alignItems: 'center',
          flexWrap: 'wrap',
          py: 0.75,
        }}
      >
        {isRefreshing && (
          <CircularProgress
            aria-label="Refreshing queue"
            size={14}
            sx={{ color: 'text.secondary', flexShrink: 0 }}
          />
        )}

        {flowRunId && (
          <Box
            data-testid="active-batch-filter-chip"
            sx={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 0.5,
              height: 30,
              pl: 1.25,
              pr: 0.5,
              maxWidth: 320,
              borderRadius: '6px',
              border: '1px solid',
              borderColor: alpha(theme.palette.primary.main, 0.45),
              backgroundColor: alpha(theme.palette.primary.main, isDark ? 0.16 : 0.08),
              color: isDark ? theme.palette.primary.light : theme.palette.primary.dark,
              fontSize: '0.75rem',
              fontWeight: 500,
              whiteSpace: 'nowrap',
            }}
          >
            <Box
              component="span"
              sx={{
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {`Batch: ${flowRunLabel || flowRunId}`}
            </Box>
            {onClearFlowRun && (
              <IconButton
                aria-label="Clear batch filter"
                onClick={onClearFlowRun}
                size="small"
                sx={{
                  minWidth: 28,
                  minHeight: 28,
                  width: 28,
                  height: 28,
                  p: 0,
                  color: 'inherit',
                  borderRadius: '4px',
                  '@media (hover: none)': {
                    minWidth: 44,
                    minHeight: 44,
                    width: 44,
                    height: 44,
                  },
                  '&:hover': {
                    backgroundColor: alpha(theme.palette.primary.main, isDark ? 0.24 : 0.14),
                  },
                  '&:focus-visible': {
                    outline: `2px solid ${theme.palette.primary.main}`,
                    outlineOffset: 1,
                  },
                }}
              >
                <CloseRoundedIcon sx={{ fontSize: 16 }} />
              </IconButton>
            )}
          </Box>
        )}

        <FormControl size="small" sx={{ minWidth: 136, maxWidth: 196 }}>
          <Select
            native
            disabled={adapterOptions.length === 0 && adapterKeys.length === 0}
            inputProps={{
              'aria-label': 'Filter by adapter',
              'data-testid': 'adapter-filter-select',
            }}
            onChange={(event) => {
              const nextValue = event.target.value
              if (!nextValue) {
                onSelectAdapterKey(null)
                return
              }
              if (nextValue !== MULTI_ADAPTER_SENTINEL) {
                onSelectAdapterKey(nextValue)
              }
            }}
            sx={{
              height: 30,
              borderRadius: '6px',
              fontSize: '0.75rem',
              fontWeight: 500,
              backgroundColor: theme.palette.background.paper,
              '& .MuiOutlinedInput-notchedOutline': {
                borderColor: adapterKeys.length > 0
                  ? alpha(theme.palette.primary.main, 0.5)
                  : theme.palette.divider,
              },
              '&:hover .MuiOutlinedInput-notchedOutline': {
                borderColor: alpha(theme.palette.primary.main, 0.55),
              },
              '&.Mui-focused .MuiOutlinedInput-notchedOutline': {
                borderColor: theme.palette.primary.main,
                borderWidth: 1,
              },
              '& .MuiNativeSelect-select': {
                py: 0,
                pl: 1.25,
                pr: 3.25,
                lineHeight: '28px',
                fontSize: '0.75rem',
                '&:focus-visible': {
                  outline: `2px solid ${theme.palette.primary.main}`,
                  outlineOffset: 2,
                  borderRadius: '6px',
                },
              },
            }}
            value={adapterSelectValue}
          >
            <option value="">All adapters</option>
            {adapterKeys.length > 1 && (
              <option value={MULTI_ADAPTER_SENTINEL}>
                {`${adapterKeys.length} adapters`}
              </option>
            )}
            {adapterOptions.map((option) => (
              <option key={option.key} value={option.key}>
                {option.label}
              </option>
            ))}
          </Select>
        </FormControl>

        <Box
          sx={{
            position: 'relative',
            display: 'inline-flex',
            alignItems: 'center',
            width: { xs: '100%', sm: 224, md: 248 },
            height: 30,
            borderRadius: '6px',
            border: '1px solid',
            borderColor: searchInput.trim()
              ? alpha(theme.palette.primary.main, 0.5)
              : theme.palette.divider,
            backgroundColor: theme.palette.background.paper,
            px: 1,
            gap: 0.75,
            transition: 'border-color 150ms ease',
            '&:hover': {
              borderColor: alpha(theme.palette.primary.main, 0.5),
            },
            '&:focus-within': {
              borderColor: theme.palette.primary.main,
              outline: `2px solid ${alpha(theme.palette.primary.main, 0.25)}`,
              outlineOffset: 0,
            },
          }}
        >
          <SearchRoundedIcon sx={{ fontSize: 16, color: 'text.secondary', flexShrink: 0 }} />
          <InputBase
            inputProps={{
              'aria-label': 'Search sessions',
            }}
            onChange={(event) => onSearchChange(event.target.value)}
            placeholder="Search papers or sessions"
            sx={{
              flex: 1,
              minWidth: 0,
              fontSize: '0.75rem',
              '& input': {
                p: 0,
                lineHeight: '28px',
              },
            }}
            value={searchInput}
          />
          {searchInput && (
            <IconButton
              aria-label="Clear search"
              onClick={() => onSearchChange('')}
              size="small"
              sx={{
                width: 24,
                height: 24,
                p: 0,
                color: 'text.secondary',
                '&:hover': {
                  color: 'text.primary',
                },
              }}
            >
              <CloseRoundedIcon sx={{ fontSize: 16 }} />
            </IconButton>
          )}
        </Box>

        {hasActiveFilters && (
          <Button
            onClick={onClearAllFilters}
            size="small"
            sx={tactileButtonSx}
            variant="outlined"
          >
            Clear filters
          </Button>
        )}
      </Stack>
    </Box>
  )
}
