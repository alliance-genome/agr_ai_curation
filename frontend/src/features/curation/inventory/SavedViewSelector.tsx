import AddRoundedIcon from '@mui/icons-material/AddRounded'
import DeleteOutlineRoundedIcon from '@mui/icons-material/DeleteOutlineRounded'
import {
  Alert,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  IconButton,
  Select,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import { useEffect, useState } from 'react'

import {
  getTactileIconButtonSx,
  tactileButtonSx,
} from '@/components/common/buttonStyles'
import type {
  CurationSavedView,
  CurationSessionFilters,
  CurationSessionSortField,
  CurationSortDirection,
} from '../types'
import {
  useCreateCurationSavedView,
  useCurationSavedViews,
  useDeleteCurationSavedView,
} from './curationInventoryService'

interface SavedViewSelectorProps {
  filters: CurationSessionFilters
  sortBy: CurationSessionSortField
  sortDirection: CurationSortDirection
  selectedViewId?: string | null
  onApplyView: (view: CurationSavedView) => void
  onClearSelection: () => void
  onErrorChange?: (errorMessage: string | null) => void
}

function buildSaveRequestFilters(filters: CurationSessionFilters): CurationSessionFilters {
  return {
    ...filters,
    statuses: [...(filters.statuses ?? [])],
    adapter_keys: [...(filters.adapter_keys ?? [])],
    tags: [...(filters.tags ?? [])],
    origin_session_id: null,
    saved_view_id: null,
  }
}

function getErrorMessage(error: unknown): string | null {
  return error instanceof Error ? error.message : null
}

export default function SavedViewSelector({
  filters,
  sortBy,
  sortDirection,
  selectedViewId,
  onApplyView,
  onClearSelection,
  onErrorChange,
}: SavedViewSelectorProps) {
  const theme = useTheme()
  const viewsQuery = useCurationSavedViews()
  const createViewMutation = useCreateCurationSavedView()
  const deleteViewMutation = useDeleteCurationSavedView()
  const [isDialogOpen, setIsDialogOpen] = useState(false)
  const [isDeleteDialogOpen, setIsDeleteDialogOpen] = useState(false)
  const [nameInput, setNameInput] = useState('')
  const [descriptionInput, setDescriptionInput] = useState('')
  const [isDefault, setIsDefault] = useState(false)
  const [localError, setLocalError] = useState<string | null>(null)

  const views = viewsQuery.data?.views ?? []
  const selectedView = views.find((view) => view.view_id === selectedViewId) ?? null
  const externalErrorMessage =
    getErrorMessage(createViewMutation.error) ||
    getErrorMessage(deleteViewMutation.error) ||
    getErrorMessage(viewsQuery.error)

  useEffect(() => {
    onErrorChange?.(externalErrorMessage)
  }, [externalErrorMessage, onErrorChange])

  function resetDialogState() {
    setNameInput('')
    setDescriptionInput('')
    setIsDefault(false)
    setLocalError(null)
  }

  function handleDialogClose() {
    if (createViewMutation.isPending) {
      return
    }

    setIsDialogOpen(false)
    resetDialogState()
  }

  function handleDeleteDialogClose() {
    if (deleteViewMutation.isPending) {
      return
    }

    setIsDeleteDialogOpen(false)
  }

  async function handleSaveCurrentView() {
    const normalizedName = nameInput.trim()
    if (!normalizedName) {
      setLocalError('Saved view name is required.')
      return
    }

    setLocalError(null)

    try {
      const response = await createViewMutation.mutateAsync({
        name: normalizedName,
        description: descriptionInput.trim() || null,
        filters: buildSaveRequestFilters(filters),
        sort_by: sortBy,
        sort_direction: sortDirection,
        is_default: isDefault,
      })
      onApplyView(response.view)
      setIsDialogOpen(false)
      resetDialogState()
    } catch {
      // React Query keeps the mutation error for display.
    }
  }

  async function handleDeleteSelectedView() {
    if (!selectedView) {
      return
    }

    setLocalError(null)

    try {
      await deleteViewMutation.mutateAsync(selectedView.view_id)
      setIsDeleteDialogOpen(false)
      onClearSelection()
    } catch {
      // React Query keeps the mutation error for display.
    }
  }

  const selectorTooltip = selectedView?.description
    || (selectedView ? 'Applies this saved filter and sort preset to the queue.' : 'Saved filter views')

  return (
    <Stack spacing={0.75} sx={{ minWidth: 0 }}>
      <Stack
        direction="row"
        spacing={0.75}
        sx={{
          alignItems: 'center',
          flexWrap: 'wrap',
        }}
      >
        <Tooltip title={selectorTooltip}>
          <FormControl size="small" sx={{ minWidth: 148, maxWidth: 210 }}>
            <Select
              native
              disabled={viewsQuery.isLoading}
              inputProps={{
                'aria-label': 'Saved view',
                'data-testid': 'saved-view-selector',
              }}
              onChange={(event) => {
                const nextValue = event.target.value
                if (!nextValue) {
                  onClearSelection()
                  return
                }

                const nextView = views.find((view) => view.view_id === nextValue)
                if (nextView) {
                  onApplyView(nextView)
                }
              }}
              sx={{
                height: 30,
                borderRadius: '6px',
                fontSize: '0.75rem',
                fontWeight: 500,
                backgroundColor: theme.palette.mode === 'dark'
                  ? alpha(theme.palette.common.white, 0.05)
                  : theme.palette.background.paper,
                '& .MuiOutlinedInput-notchedOutline': {
                  borderColor: theme.palette.divider,
                },
                '&:hover .MuiOutlinedInput-notchedOutline': {
                  borderColor: alpha(theme.palette.primary.main, 0.45),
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
              value={selectedView?.view_id ?? ''}
            >
              <option value="">All views</option>
              {views.map((view) => (
                <option key={view.view_id} value={view.view_id}>
                  {view.is_default ? `${view.name} (default)` : view.name}
                </option>
              ))}
            </Select>
          </FormControl>
        </Tooltip>

        <Button
          onClick={() => {
            setLocalError(null)
            setIsDialogOpen(true)
          }}
          size="small"
          startIcon={<AddRoundedIcon sx={{ fontSize: 16 }} />}
          sx={tactileButtonSx}
          variant="outlined"
        >
          Save view
        </Button>

        {selectedView && (
          <Tooltip title="Delete saved view">
            <span>
              <IconButton
                aria-label="Delete saved view"
                disabled={deleteViewMutation.isPending}
                onClick={() => {
                  setLocalError(null)
                  setIsDeleteDialogOpen(true)
                }}
                size="small"
                sx={{
                  ...getTactileIconButtonSx(theme),
                  color: theme.palette.text.secondary,
                  '&:hover': {
                    color: theme.palette.error.main,
                    borderColor: alpha(theme.palette.error.main, 0.45),
                    backgroundColor: alpha(theme.palette.error.main, 0.08),
                  },
                }}
              >
                {deleteViewMutation.isPending ? (
                  <CircularProgress color="inherit" size={14} />
                ) : (
                  <DeleteOutlineRoundedIcon sx={{ fontSize: 16 }} />
                )}
              </IconButton>
            </span>
          </Tooltip>
        )}

        {viewsQuery.isLoading && <CircularProgress size={14} aria-label="Loading saved views" />}
      </Stack>

      {!onErrorChange && externalErrorMessage && (
        <Alert severity="warning" sx={{ py: 0.25 }}>
          {externalErrorMessage}
        </Alert>
      )}

      <Dialog fullWidth maxWidth="sm" onClose={handleDialogClose} open={isDialogOpen}>
        <DialogTitle>Save current filters</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ pt: 1 }}>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              Save the current filter and sort state so you can recall it later from the queue.
            </Typography>
            <TextField
              autoFocus
              label="View name"
              onChange={(event) => setNameInput(event.target.value)}
              required
              size="small"
              value={nameInput}
            />
            <TextField
              label="Description"
              minRows={2}
              multiline
              onChange={(event) => setDescriptionInput(event.target.value)}
              placeholder="Optional note for teammates or future you"
              size="small"
              value={descriptionInput}
            />
            <FormControlLabel
              control={
                <Checkbox
                  checked={isDefault}
                  onChange={(event) => setIsDefault(event.target.checked)}
                />
              }
              label="Mark as my default saved view"
            />
            {localError && <Alert severity="warning">{localError}</Alert>}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={handleDialogClose}>Cancel</Button>
          <Button
            disabled={createViewMutation.isPending}
            onClick={() => {
              void handleSaveCurrentView()
            }}
            variant="contained"
          >
            {createViewMutation.isPending ? 'Saving...' : 'Save view'}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog
        fullWidth
        maxWidth="xs"
        onClose={handleDeleteDialogClose}
        open={isDeleteDialogOpen}
      >
        <DialogTitle>Delete saved view?</DialogTitle>
        <DialogContent>
          <Stack spacing={1.5} sx={{ pt: 1 }}>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              {selectedView
                ? `Delete "${selectedView.name}" permanently?`
                : 'Delete this saved view permanently?'}
            </Typography>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              This action cannot be undone.
            </Typography>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={handleDeleteDialogClose}>Cancel</Button>
          <Button
            color="error"
            disabled={deleteViewMutation.isPending || !selectedView}
            onClick={() => {
              void handleDeleteSelectedView()
            }}
            variant="contained"
          >
            {deleteViewMutation.isPending ? 'Deleting...' : 'Delete saved view'}
          </Button>
        </DialogActions>
      </Dialog>
    </Stack>
  )
}
