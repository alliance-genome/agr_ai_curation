import { useMemo } from 'react'

import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import SearchRoundedIcon from '@mui/icons-material/SearchRounded'
import {
  Box,
  Button,
  Checkbox,
  Divider,
  IconButton,
  InputBase,
  Popover,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import { MONO_FONT_FAMILY } from '@/theme'
import {
  isColumnFilterActive,
  type ColumnFilterEntry,
  type DistinctColumnValueOption,
} from './gridColumnFilterSort'

export interface ColumnFilterPopoverProps {
  anchorEl: HTMLElement | null
  columnLabel: string
  filter: ColumnFilterEntry
  options: readonly DistinctColumnValueOption[]
  onChange: (nextFilter: ColumnFilterEntry) => void
  onClear: () => void
  onClose: () => void
}

export default function ColumnFilterPopover({
  anchorEl,
  columnLabel,
  filter,
  options,
  onChange,
  onClear,
  onClose,
}: ColumnFilterPopoverProps) {
  const theme = useTheme()
  const open = Boolean(anchorEl)
  const active = isColumnFilterActive(filter)

  const visibleOptions = useMemo(() => {
    const q = filter.query.trim().toLowerCase()
    if (!q) {
      return options
    }
    return options.filter((option) => (
      option.searchableText.includes(q)
      || option.label.toLowerCase().includes(q)
      || (option.identifierText?.toLowerCase().includes(q) ?? false)
    ))
  }, [filter.query, options])

  const toggleValue = (valueKey: string) => {
    const exists = filter.selectedValues.includes(valueKey)
    const nextSelected = exists
      ? filter.selectedValues.filter((item) => item !== valueKey)
      : [...filter.selectedValues, valueKey]
    onChange({
      ...filter,
      selectedValues: nextSelected,
    })
  }

  return (
    <Popover
      anchorEl={anchorEl}
      anchorOrigin={{ horizontal: 'left', vertical: 'bottom' }}
      onClose={onClose}
      open={open}
      slotProps={{
        paper: {
          sx: {
            mt: 0.5,
            width: 276,
            maxWidth: 'calc(100vw - 24px)',
            borderRadius: '8px',
            border: `1px solid ${theme.palette.divider}`,
            boxShadow: theme.palette.mode === 'dark'
              ? '0 12px 32px rgba(0, 0, 0, 0.55)'
              : '0 10px 28px rgba(15, 23, 42, 0.14)',
            backgroundImage: 'none',
            overflow: 'hidden',
          },
        },
      }}
      transformOrigin={{ horizontal: 'left', vertical: 'top' }}
    >
      <Box
        aria-label={`Filter ${columnLabel}`}
        data-testid="column-filter-popover"
        role="dialog"
      >
      <Box sx={{ px: 1.5, pt: 1.25, pb: 1 }}>
        <Typography
          noWrap
          sx={{
            fontSize: '0.75rem',
            fontWeight: 600,
            color: 'text.primary',
            mb: 0.75,
          }}
        >
          Filter {columnLabel}
        </Typography>

        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 0.5,
            height: 30,
            px: 0.875,
            borderRadius: '6px',
            border: `1px solid ${theme.palette.divider}`,
            backgroundColor: theme.palette.mode === 'dark'
              ? alpha(theme.palette.common.white, 0.04)
              : theme.palette.background.paper,
            '&:focus-within': {
              borderColor: theme.palette.primary.main,
            },
          }}
        >
          <SearchRoundedIcon sx={{ fontSize: 15, color: 'text.secondary', flexShrink: 0 }} />
          <InputBase
            autoFocus
            inputProps={{
              'aria-label': `Filter ${columnLabel} values`,
            }}
            onChange={(event) => onChange({ ...filter, query: event.target.value })}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault()
                onClose()
              }
            }}
            placeholder="Name, ID, or wording…"
            sx={{
              flex: 1,
              minWidth: 0,
              fontSize: '0.75rem',
              '& input': { p: 0 },
            }}
            value={filter.query}
          />
          {filter.query ? (
            <IconButton
              aria-label={`Clear ${columnLabel} search`}
              onClick={() => onChange({ ...filter, query: '' })}
              size="small"
              sx={{ p: 0.25, color: 'text.secondary' }}
            >
              <CloseRoundedIcon sx={{ fontSize: 13 }} />
            </IconButton>
          ) : null}
        </Box>
      </Box>

      <Divider />

      <Box
        data-testid="column-filter-options"
        sx={{
          maxHeight: 216,
          overflowY: 'auto',
          py: 0.5,
          scrollbarWidth: 'thin',
        }}
      >
        {visibleOptions.length === 0 ? (
          <Typography
            sx={{
              px: 1.5,
              py: 2,
              textAlign: 'center',
              fontSize: '0.75rem',
              color: 'text.secondary',
            }}
          >
            No distinct values match
          </Typography>
        ) : (
          visibleOptions.map((option) => {
            const checked = filter.selectedValues.includes(option.valueKey)
            return (
              <Box
                component="label"
                key={option.valueKey || '__empty__'}
                sx={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 0.75,
                  px: 1,
                  py: 0.5,
                  cursor: 'pointer',
                  '&:hover': {
                    backgroundColor: theme.palette.action.hover,
                  },
                }}
              >
                <Checkbox
                  checked={checked}
                  onChange={() => toggleValue(option.valueKey)}
                  size="small"
                  sx={{ p: 0.25, flexShrink: 0 }}
                />
                <Stack sx={{ minWidth: 0, flex: 1 }}>
                  <Typography
                    noWrap
                    title={option.identifierText ? `${option.label} (${option.identifierText})` : option.label}
                    sx={{
                      fontSize: '0.75rem',
                      fontWeight: checked ? 600 : 400,
                      color: option.valueKey === '' ? 'text.secondary' : 'text.primary',
                      fontStyle: option.valueKey === '' ? 'italic' : 'normal',
                      lineHeight: 1.3,
                    }}
                  >
                    {option.label}
                  </Typography>
                  {option.identifierText ? (
                    <Typography
                      noWrap
                      sx={{
                        fontFamily: MONO_FONT_FAMILY,
                        fontSize: '0.65625rem',
                        color: 'text.secondary',
                        lineHeight: 1.2,
                      }}
                    >
                      {option.identifierText}
                    </Typography>
                  ) : null}
                </Stack>
                <Typography
                  sx={{
                    fontFamily: MONO_FONT_FAMILY,
                    fontSize: '0.6875rem',
                    color: 'text.secondary',
                    flexShrink: 0,
                    px: 0.5,
                  }}
                >
                  {option.count}
                </Typography>
              </Box>
            )
          })
        )}
      </Box>

      <Divider />

      <Stack
        direction="row"
        sx={{
          px: 1.25,
          py: 0.875,
          alignItems: 'center',
          justifyContent: 'space-between',
          backgroundColor: theme.palette.mode === 'dark'
            ? alpha(theme.palette.common.white, 0.02)
            : '#f8fafd',
        }}
      >
        <Button
          disabled={!active}
          onClick={onClear}
          size="small"
          sx={{ fontSize: '0.75rem', textTransform: 'none', minWidth: 0, px: 1 }}
          variant="text"
        >
          Clear
        </Button>
        <Button
          onClick={onClose}
          size="small"
          sx={{ fontSize: '0.75rem', textTransform: 'none', minWidth: 0, px: 1.5 }}
          variant="contained"
        >
          Done
        </Button>
      </Stack>
      </Box>
    </Popover>
  )
}
