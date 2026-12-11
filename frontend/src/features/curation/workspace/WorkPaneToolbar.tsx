import { useState, type RefObject } from 'react'

import AddRoundedIcon from '@mui/icons-material/AddRounded'
import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import KeyboardArrowDownRoundedIcon from '@mui/icons-material/KeyboardArrowDownRounded'
import SearchRoundedIcon from '@mui/icons-material/SearchRounded'
import {
  Box,
  Button,
  ButtonBase,
  Divider,
  IconButton,
  InputBase,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import { tactileButtonSx } from '@/components/common/buttonStyles'
import type { HorizontalGridDensity } from '@/features/curation/grid/HorizontalCurationGrid'
import { MONO_FONT_FAMILY } from '@/theme'

export type WorkPaneStatusFilter =
  | 'all'
  | 'pending'
  | 'needs_attention'
  | 'accepted'
  | 'rejected'

export interface WorkPaneStatusCounts {
  all: number
  pending: number
  needsAttention: number
  accepted: number
  rejected: number
}

export interface WorkPaneToolbarProps {
  statusFilter: WorkPaneStatusFilter
  onStatusFilterChange: (nextFilter: WorkPaneStatusFilter) => void
  statusCounts: WorkPaneStatusCounts
  searchQuery: string
  onSearchQueryChange: (nextQuery: string) => void
  searchInputRef?: RefObject<HTMLInputElement | null>
  validatedPendingCount: number
  decisionPending: boolean
  isPdfVisible: boolean
  density: HorizontalGridDensity
  onDensityChange: (nextDensity: HorizontalGridDensity) => void
  showIdentifiers?: boolean
  onShowIdentifiersChange?: (nextShowIdentifiers: boolean) => void
  pinnedColumnCount: number
  onClearPins: () => void
  onAcceptAllValidated: () => void
  onAddObject: () => void
  onTogglePdf: () => void
}

const FILTER_TABS: ReadonlyArray<{
  key: WorkPaneStatusFilter
  label: string
  countKey: keyof WorkPaneStatusCounts
  showWarnDot?: boolean
}> = [
  { key: 'all', label: 'All', countKey: 'all' },
  { key: 'pending', label: 'Pending', countKey: 'pending' },
  { key: 'needs_attention', label: 'Needs attention', countKey: 'needsAttention', showWarnDot: true },
  { key: 'accepted', label: 'Accepted', countKey: 'accepted' },
  { key: 'rejected', label: 'Rejected', countKey: 'rejected' },
]

export default function WorkPaneToolbar({
  statusFilter,
  onStatusFilterChange,
  statusCounts,
  searchQuery,
  onSearchQueryChange,
  searchInputRef,
  validatedPendingCount,
  decisionPending,
  isPdfVisible,
  density,
  onDensityChange,
  showIdentifiers = true,
  onShowIdentifiersChange,
  pinnedColumnCount,
  onClearPins,
  onAcceptAllValidated,
  onAddObject,
  onTogglePdf,
}: WorkPaneToolbarProps) {
  const theme = useTheme()
  const [viewAnchorEl, setViewAnchorEl] = useState<HTMLElement | null>(null)
  const viewMenuOpen = Boolean(viewAnchorEl)

  return (
    <Box
      data-testid="work-pane-toolbar"
      data-theme-mode={theme.palette.mode}
      sx={{
        minHeight: 44,
        px: 1.75,
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: 1.25,
        borderBottom: `1px solid ${theme.palette.divider}`,
        backgroundColor: theme.palette.mode === 'dark'
          ? alpha(theme.palette.common.white, 0.025)
          : '#f8fafd',
        flexShrink: 0,
      }}
    >
      {/* Role 3: Classic bottom-border underline filter tabs (NOT pills) */}
      <Box
        aria-label="Filter records by status"
        component="nav"
        role="tablist"
        sx={{
          display: 'flex',
          alignItems: 'stretch',
          alignSelf: 'stretch',
          gap: 1.75,
          minHeight: 44,
          flexWrap: 'wrap',
        }}
      >
        {FILTER_TABS.map((tab) => {
          const count = statusCounts[tab.countKey]
          const active = statusFilter === tab.key
          return (
            <ButtonBase
              aria-selected={active}
              key={tab.key}
              onClick={() => onStatusFilterChange(tab.key)}
              role="tab"
              sx={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 0.625,
                fontSize: '0.75rem',
                fontWeight: 500,
                color: active ? 'primary.main' : 'text.secondary',
                borderBottom: '2px solid',
                borderBottomColor: active ? 'primary.main' : 'transparent',
                px: 0.25,
                py: 0.75,
                whiteSpace: 'nowrap',
                transition: 'color 150ms ease, border-color 150ms ease',
                '&:hover': {
                  color: active ? 'primary.main' : 'text.primary',
                },
                '&:focus-visible': {
                  outline: `2px solid ${theme.palette.primary.main}`,
                  outlineOffset: -2,
                },
              }}
            >
              {tab.showWarnDot && count > 0 ? (
                <Box
                  aria-hidden
                  component="span"
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: '50%',
                    backgroundColor: 'warning.main',
                    flexShrink: 0,
                  }}
                />
              ) : null}
              <span>{tab.label}</span>
              {' '}
              <Box
                component="span"
                sx={{
                  fontSize: '0.6875rem',
                  fontWeight: 400,
                  color: active ? 'primary.main' : 'text.secondary',
                  opacity: active ? 0.9 : 0.75,
                }}
              >
                {count}
              </Box>
            </ButtonBase>
          )
        })}
      </Box>

      {/* Role 4: Inline search + ONE primary blue CTA + tactile controls */}
      <Stack
        direction="row"
        spacing={0.875}
        useFlexGap
        sx={{
          alignItems: 'center',
          flexWrap: 'wrap',
          py: 0.75,
          flexShrink: 0,
        }}
      >
        <Box
          sx={{
            position: 'relative',
            display: 'inline-flex',
            alignItems: 'center',
            width: 164,
            height: 28,
            borderRadius: '6px',
            border: `1px solid ${theme.palette.divider}`,
            backgroundColor: theme.palette.background.paper,
            px: 0.75,
            gap: 0.5,
            '&:focus-within': {
              borderColor: theme.palette.primary.main,
            },
          }}
        >
          <SearchRoundedIcon sx={{ fontSize: 14, color: 'text.secondary', flexShrink: 0 }} />
          <InputBase
            inputProps={{
              'aria-label': 'Filter records',
            }}
            inputRef={searchInputRef}
            onChange={(event) => onSearchQueryChange(event.target.value)}
            placeholder="Filter records…"
            sx={{
              flex: 1,
              minWidth: 0,
              fontSize: '0.75rem',
              '& input': {
                p: 0,
              },
            }}
            value={searchQuery}
          />
          {searchQuery ? (
            <IconButton
              aria-label="Clear filter"
              onClick={() => onSearchQueryChange('')}
              size="small"
              sx={{ p: 0.125, color: 'text.secondary' }}
            >
              <CloseRoundedIcon sx={{ fontSize: 13 }} />
            </IconButton>
          ) : (
            <Typography
              aria-hidden
              component="span"
              sx={{
                fontFamily: MONO_FONT_FAMILY,
                fontSize: '0.6875rem',
                color: 'text.secondary',
                opacity: 0.7,
                userSelect: 'none',
              }}
            >
              /
            </Typography>
          )}
        </Box>

        <Tooltip
          title={validatedPendingCount > 0
            ? `Accept all ${validatedPendingCount} validated ${validatedPendingCount === 1 ? 'record' : 'records'} in this session`
            : 'No validated pending records in this session'}
        >
          <span>
            <Button
              color="primary"
              disabled={validatedPendingCount === 0 || decisionPending}
              onClick={onAcceptAllValidated}
              size="small"
              variant="contained"
              sx={{
                height: 30,
                px: 1.375,
                borderRadius: '6px',
                fontSize: '0.75rem',
                fontWeight: 500,
                letterSpacing: 0,
                textTransform: 'none',
                whiteSpace: 'nowrap',
                boxShadow: theme.palette.mode === 'dark'
                  ? '0 1px 3px rgba(37, 99, 235, 0.4)'
                  : '0 1px 2px rgba(21, 101, 192, 0.25)',
              }}
            >
              {validatedPendingCount > 0
                ? `Accept all validated (${validatedPendingCount})`
                : 'Accept all validated'}
            </Button>
          </span>
        </Tooltip>

        <Button
          aria-label="Add object"
          onClick={onAddObject}
          size="small"
          startIcon={<AddRoundedIcon sx={{ fontSize: 15 }} />}
          sx={tactileButtonSx}
          variant="outlined"
        >
          Add
        </Button>

        <Button
          aria-controls={viewMenuOpen ? 'work-pane-view-menu' : undefined}
          aria-expanded={viewMenuOpen ? 'true' : undefined}
          aria-haspopup="menu"
          aria-label="View options"
          endIcon={<KeyboardArrowDownRoundedIcon sx={{ fontSize: 15 }} />}
          onClick={(event) => setViewAnchorEl(event.currentTarget)}
          size="small"
          sx={tactileButtonSx}
          variant="outlined"
        >
          View
        </Button>

        <Menu
          anchorEl={viewAnchorEl}
          anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
          id="work-pane-view-menu"
          onClose={() => setViewAnchorEl(null)}
          open={viewMenuOpen}
          slotProps={{
            paper: {
              sx: {
                mt: 0.5,
                minWidth: 215,
                borderRadius: '8px',
                border: `1px solid ${theme.palette.divider}`,
              },
            },
          }}
          transformOrigin={{ horizontal: 'right', vertical: 'top' }}
        >
          <Typography
            sx={{
              px: 1.5,
              py: 0.5,
              fontSize: '0.6875rem',
              fontWeight: 600,
              color: 'text.secondary',
            }}
          >
            Row density
          </Typography>
          <MenuItem
            onClick={() => {
              onDensityChange('comfortable')
              setViewAnchorEl(null)
            }}
            selected={density === 'comfortable'}
            sx={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.75rem', minHeight: 32 }}
          >
            <span>Comfortable</span>
            {density === 'comfortable' ? <CheckRoundedIcon sx={{ fontSize: 15 }} /> : null}
          </MenuItem>
          <MenuItem
            onClick={() => {
              onDensityChange('compact')
              setViewAnchorEl(null)
            }}
            selected={density === 'compact'}
            sx={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.75rem', minHeight: 32 }}
          >
            <span>Compact</span>
            {density === 'compact' ? <CheckRoundedIcon sx={{ fontSize: 15 }} /> : null}
          </MenuItem>
          {onShowIdentifiersChange ? (
            <>
              <Divider sx={{ my: 0.5 }} />
              <MenuItem
                aria-checked={showIdentifiers}
                onClick={() => {
                  onShowIdentifiersChange(!showIdentifiers)
                  setViewAnchorEl(null)
                }}
                role="menuitemcheckbox"
                selected={showIdentifiers}
                sx={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.75rem', minHeight: 32 }}
              >
                <span>Show ID badges</span>
                {showIdentifiers ? <CheckRoundedIcon sx={{ fontSize: 15 }} /> : null}
              </MenuItem>
            </>
          ) : null}
          <Divider sx={{ my: 0.5 }} />
          <MenuItem
            disabled={pinnedColumnCount === 0}
            onClick={() => {
              onClearPins()
              setViewAnchorEl(null)
            }}
            sx={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.75rem', minHeight: 32 }}
          >
            <span>Clear pinned columns</span>
            <Box
              component="span"
              sx={{
                fontFamily: MONO_FONT_FAMILY,
                fontSize: '0.6875rem',
                color: 'text.secondary',
              }}
            >
              {pinnedColumnCount}
            </Box>
          </MenuItem>
          <MenuItem
            onClick={() => {
              onTogglePdf()
              setViewAnchorEl(null)
            }}
            sx={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.75rem', minHeight: 32 }}
          >
            <span>{isPdfVisible ? 'Hide PDF viewer' : 'Show PDF viewer'}</span>
            <Box
              component="kbd"
              sx={{
                px: 0.5,
                borderRadius: '3px',
                border: `1px solid ${theme.palette.divider}`,
                fontFamily: MONO_FONT_FAMILY,
                fontSize: '0.6875rem',
                color: 'text.secondary',
              }}
            >
              [
            </Box>
          </MenuItem>
        </Menu>
      </Stack>
    </Box>
  )
}
