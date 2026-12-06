import React, { useState } from 'react';
import {
  Box,
  Button,
  IconButton,
  InputAdornment,
  Popover,
  Stack,
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
  alpha,
} from '@mui/material';
import {
  Clear,
  DateRange,
  Search,
} from '@mui/icons-material';
import { DatePicker } from '@mui/x-date-pickers/DatePicker';
import { LocalizationProvider } from '@mui/x-date-pickers/LocalizationProvider';
import { AdapterDateFns } from '@mui/x-date-pickers/AdapterDateFns';
import { getTactileButtonSx } from '@/components/common/buttonStyles';
import type { DocumentFilter } from '../../services/weaviate';

interface InlineFilterBarProps {
  filters: DocumentFilter;
  onFilterChange: (filters: DocumentFilter) => void;
  onClear: () => void;
}

type StatusTabValue = 'all' | 'ready' | 'processing' | 'failed';

const STATUS_TAB_TO_EMBEDDING_STATUS: Record<StatusTabValue, string[] | undefined> = {
  all: undefined,
  ready: ['completed'],
  processing: ['processing', 'pending'],
  failed: ['failed', 'partial'],
};

function resolveStatusTab(embeddingStatus: string[] | undefined): StatusTabValue {
  if (!embeddingStatus || embeddingStatus.length === 0) {
    return 'all';
  }
  if (embeddingStatus.includes('completed')) {
    return 'ready';
  }
  if (embeddingStatus.includes('processing') || embeddingStatus.includes('pending')) {
    return 'processing';
  }
  if (embeddingStatus.includes('failed') || embeddingStatus.includes('partial')) {
    return 'failed';
  }
  return 'all';
}

const InlineFilterBar: React.FC<InlineFilterBarProps> = ({
  filters,
  onFilterChange,
  onClear,
}) => {
  const [dateAnchorEl, setDateAnchorEl] = useState<HTMLElement | null>(null);
  const activeStatusTab = resolveStatusTab(filters.embeddingStatus);

  const handleStatusTabChange = (_event: React.SyntheticEvent, nextTab: StatusTabValue) => {
    onFilterChange({
      ...filters,
      embeddingStatus: STATUS_TAB_TO_EMBEDDING_STATUS[nextTab],
    });
  };

  const handleSearchChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    onFilterChange({ ...filters, searchTerm: event.target.value || undefined });
  };

  const handleDateChange = (field: 'dateFrom' | 'dateTo', value: Date | null) => {
    onFilterChange({ ...filters, [field]: value || undefined });
  };

  const clearSearch = () => {
    onFilterChange({ ...filters, searchTerm: undefined });
  };

  const clearDates = () => {
    onFilterChange({ ...filters, dateFrom: undefined, dateTo: undefined });
    setDateAnchorEl(null);
  };

  const isValidDate = (date: Date | null | undefined): date is Date => (
    date instanceof Date && !Number.isNaN(date.getTime())
  );

  const validDateFrom = isValidDate(filters.dateFrom) ? filters.dateFrom : undefined;
  const validDateTo = isValidDate(filters.dateTo) ? filters.dateTo : undefined;
  const hasDateFilter = Boolean(validDateFrom || validDateTo);
  const hasActiveFilters = Boolean(
    filters.searchTerm
    || (filters.embeddingStatus && filters.embeddingStatus.length > 0)
    || hasDateFilter,
  );

  const formatDateLabel = () => {
    if (validDateFrom && validDateTo) {
      return `${validDateFrom.toLocaleDateString()} – ${validDateTo.toLocaleDateString()}`;
    }
    if (validDateFrom) return `From ${validDateFrom.toLocaleDateString()}`;
    if (validDateTo) return `Until ${validDateTo.toLocaleDateString()}`;
    return 'Date';
  };

  return (
    <LocalizationProvider dateAdapter={AdapterDateFns}>
      <Box
        data-testid="documents-inline-filter-bar"
        sx={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1.5,
          minHeight: 42,
        }}
      >
        <Tabs
          value={activeStatusTab}
          onChange={handleStatusTabChange}
          aria-label="Filter documents by status"
          sx={{
            minHeight: 42,
            '& .MuiTab-root': {
              minHeight: 42,
              minWidth: 'auto',
              px: 1.5,
              py: 0.75,
              fontSize: '0.8125rem',
            },
          }}
        >
          <Tab value="all" label="All" />
          <Tab value="ready" label="Ready" />
          <Tab value="processing" label="Processing" />
          <Tab value="failed" label="Failed" />
        </Tabs>

        <Stack
          direction="row"
          spacing={1}
          useFlexGap
          sx={{
            alignItems: 'center',
            flexWrap: 'wrap',
            py: 0.5,
          }}
        >
          <Tooltip title="Filter by date" describeChild>
            <Button
              size="small"
              variant="outlined"
              startIcon={<DateRange sx={{ fontSize: 16 }} />}
              onClick={(event) => setDateAnchorEl(event.currentTarget)}
              aria-haspopup="dialog"
              aria-expanded={dateAnchorEl ? 'true' : undefined}
              sx={(theme) => ({
                ...getTactileButtonSx(theme),
                ...(hasDateFilter
                  ? {
                      bgcolor: alpha(
                        theme.palette.primary.main,
                        theme.palette.mode === 'dark' ? 0.16 : 0.1,
                      ),
                      borderColor: alpha(theme.palette.primary.main, 0.4),
                      color: theme.palette.mode === 'dark'
                        ? theme.palette.primary.light
                        : theme.palette.primary.dark,
                    }
                  : {}),
              })}
            >
              {hasDateFilter ? formatDateLabel() : 'Date'}
            </Button>
          </Tooltip>
          <Popover
            open={Boolean(dateAnchorEl)}
            anchorEl={dateAnchorEl}
            onClose={() => setDateAnchorEl(null)}
            anchorOrigin={{ vertical: 'bottom', horizontal: 'left' }}
            transformOrigin={{ vertical: 'top', horizontal: 'left' }}
            slotProps={{
              paper: {
                role: 'dialog',
                'aria-label': 'Filter by date range',
              },
            }}
          >
            <Box sx={{ p: 2, minWidth: 280 }}>
              <Typography variant="subtitle2" gutterBottom>
                Date Range
              </Typography>
              <Stack spacing={2}>
                <DatePicker
                  label="From"
                  value={filters.dateFrom || null}
                  onChange={(value) => handleDateChange('dateFrom', value)}
                  slotProps={{
                    textField: { size: 'small', fullWidth: true },
                  }}
                />
                <DatePicker
                  label="To"
                  value={filters.dateTo || null}
                  onChange={(value) => handleDateChange('dateTo', value)}
                  slotProps={{
                    textField: { size: 'small', fullWidth: true },
                  }}
                />
                <Box sx={{ display: 'flex', justifyContent: 'flex-end', gap: 1 }}>
                  <Button size="small" onClick={clearDates}>
                    Clear
                  </Button>
                  <Button
                    size="small"
                    variant="contained"
                    onClick={() => setDateAnchorEl(null)}
                  >
                    Done
                  </Button>
                </Box>
              </Stack>
            </Box>
          </Popover>

          <TextField
            size="small"
            placeholder="Search documents..."
            value={filters.searchTerm || ''}
            onChange={handleSearchChange}
            sx={{
              minWidth: 200,
              width: { xs: '100%', sm: 240 },
              '& .MuiOutlinedInput-root': {
                height: 30,
                borderRadius: '6px',
                fontSize: '0.8125rem',
              },
              '& .MuiOutlinedInput-input': {
                py: 0.5,
              },
            }}
            slotProps={{
              htmlInput: {
                'aria-label': 'Search documents',
              },
              input: {
                startAdornment: (
                  <InputAdornment position="start">
                    <Search sx={{ fontSize: 16, color: 'text.secondary' }} />
                  </InputAdornment>
                ),
                endAdornment: filters.searchTerm ? (
                  <InputAdornment position="end">
                    <IconButton
                      size="small"
                      aria-label="Clear search"
                      onClick={clearSearch}
                      edge="end"
                    >
                      <Clear sx={{ fontSize: 16 }} />
                    </IconButton>
                  </InputAdornment>
                ) : undefined,
              },
            }}
          />

          {hasActiveFilters && (
            <Button
              size="small"
              variant="text"
              startIcon={<Clear sx={{ fontSize: 16 }} />}
              onClick={onClear}
              sx={{
                minHeight: 30,
                height: 30,
                px: 1,
                fontSize: '0.75rem',
                color: 'text.secondary',
              }}
            >
              Clear
            </Button>
          )}
        </Stack>
      </Box>
    </LocalizationProvider>
  );
};

export default InlineFilterBar;
