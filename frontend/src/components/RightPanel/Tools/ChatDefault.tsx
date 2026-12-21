import React, { useCallback, useEffect, useMemo, useState } from 'react'
import HelpOutlineIcon from '@mui/icons-material/HelpOutlined'
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import { modeLabel, preferenceSummary, useChatRoutePreference } from '@/hooks/useChatRoutePreference'
import {
  ChatRoutePreferenceApiError,
  fetchChatRouteTargets,
  type ChatRouteMode,
  type ChatRoutePreferenceUpdate,
  type ChatRouteTarget,
} from '@/services/chatRoutePreferenceService'

function updateForTarget(target: ChatRouteTarget): ChatRoutePreferenceUpdate {
  return target.kind === 'agent'
    ? { mode: 'agent', agent_id: target.id, flow_id: null }
    : { mode: 'flow', agent_id: null, flow_id: target.id }
}

const ChatDefault: React.FC = () => {
  const theme = useTheme()
  const { preference, isSaving, save: mutation } = useChatRoutePreference()
  const { data: confirmed, isPending: isLoading, error: loadError } = preference
  const [draftMode, setDraftMode] = useState<ChatRouteMode>('automatic')
  const [targets, setTargets] = useState<ChatRouteTarget[] | null>(null)
  const [isPickerLoading, setIsPickerLoading] = useState(false)
  const [pickerError, setPickerError] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [failedUpdate, setFailedUpdate] = useState<ChatRoutePreferenceUpdate | 'automatic' | null>(null)
  const [helpOpen, setHelpOpen] = useState(false)
  const [pickerQuery, setPickerQuery] = useState('')

  useEffect(() => {
    if (!confirmed) return
    setDraftMode(confirmed.mode)
    setPickerQuery('')
    setFailedUpdate(null)
    setSaveError(null)
  }, [confirmed])

  const loadTargets = useCallback(async () => {
    setIsPickerLoading(true)
    setPickerError(null)
    try {
      setTargets(await fetchChatRouteTargets())
    } catch (error) {
      setPickerError(error instanceof Error ? error.message : 'Could not load chat default choices.')
    } finally {
      setIsPickerLoading(false)
    }
  }, [])

  useEffect(() => {
    if (draftMode !== 'automatic' && targets === null && !isPickerLoading && !pickerError) {
      void loadTargets()
    }
  }, [draftMode, isPickerLoading, loadTargets, pickerError, targets])

  const save = async (update: ChatRoutePreferenceUpdate | 'automatic') => {
    if (isSaving) return
    setSaveError(null)
    try {
      const result = await mutation.mutateAsync(update)
      setDraftMode(result.mode)
      setPickerQuery('')
      setFailedUpdate(null)
    } catch (error) {
      const rejectedTarget = update !== 'automatic'
        && error instanceof ChatRoutePreferenceApiError
        && error.status === 404
      if (rejectedTarget) {
        const rejectedId = update.mode === 'agent' ? update.agent_id : update.flow_id
        setTargets((current) => current?.filter(
          (target) => target.kind !== update.mode || target.id !== rejectedId,
        ) ?? null)
        setFailedUpdate(null)
        setSaveError('That selection is no longer available. Your previous selection is still active. Choose another.')
      } else {
        setFailedUpdate(update)
        setSaveError("We couldn't save your chat default. Your previous selection is still active.")
      }
      setDraftMode(confirmed?.mode ?? 'automatic')
    }
  }

  const visibleTargets = useMemo(
    () => (targets ?? []).filter((target) => target.kind === draftMode && target.available),
    [draftMode, targets],
  )

  const handleModeChange = (_event: React.MouseEvent<HTMLElement>, nextMode: ChatRouteMode | null) => {
    if (nextMode === null || isSaving) return
    setSaveError(null)
    setFailedUpdate(null)
    mutation.reset()
    setPickerQuery('')
    if (nextMode === 'automatic') {
      void save('automatic')
      return
    }
    setDraftMode(nextMode)
  }

  if (isLoading) {
    return (
      <Box aria-label="Loading chat default" sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
        <CircularProgress size={24} />
      </Box>
    )
  }

  if (!confirmed) {
    return (
      <Alert
        severity="error"
        action={<Button color="inherit" onClick={() => void preference.refetch()} sx={{ minHeight: 44 }}>Try again</Button>}
      >
        {loadError?.message ?? 'Could not load your chat default.'}
      </Alert>
    )
  }

  const savedMessage = mutation.data?.mode === confirmed.mode && mutation.data.target?.id === confirmed.target?.id
    ? `Saved: ${preferenceSummary(confirmed)}`
    : ''
  const unavailable = confirmed.mode !== 'automatic' && confirmed.status === 'unavailable'

  return (
    <Box
      component="section"
      aria-labelledby="chat-default-title"
      sx={{
        border: `1px solid ${theme.palette.divider}`,
        borderRadius: 1,
        p: 2,
        minWidth: 0,
        backgroundColor: alpha(theme.palette.background.paper, 0.52),
      }}
    >
      <Stack spacing={1.5}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography id="chat-default-title" variant="subtitle1" sx={{
              fontWeight: 600
            }}>
              Chat default
            </Typography>
            <Typography variant="body2" noWrap title={preferenceSummary(confirmed)} sx={{
              color: "text.secondary"
            }}>
              Current: {preferenceSummary(confirmed)}
            </Typography>
          </Box>
          <IconButton
            aria-label="About chat default"
            onClick={() => setHelpOpen(true)}
            sx={{ minWidth: 44, minHeight: 44 }}
          >
            <HelpOutlineIcon />
          </IconButton>
        </Box>

        {unavailable && (
          <Alert severity="warning">
            This saved {confirmed.mode} is no longer available. Choose another {confirmed.mode} or use Automatic routing.
          </Alert>
        )}

        <Box>
          <Typography id="chat-default-mode-label" variant="caption" component="div" sx={{ mb: 0.5 }}>
            Use for future chat requests
          </Typography>
          <ToggleButtonGroup
            exclusive
            fullWidth
            size="small"
            value={draftMode}
            onChange={handleModeChange}
            aria-labelledby="chat-default-mode-label"
            disabled={isSaving}
            sx={{
              '& .MuiToggleButton-root': { minHeight: 44, px: 0.75, textTransform: 'none' },
            }}
          >
            <ToggleButton value="automatic">Automatic</ToggleButton>
            <ToggleButton value="agent">Agent</ToggleButton>
            <ToggleButton value="flow">Flow</ToggleButton>
          </ToggleButtonGroup>
        </Box>

        {draftMode !== 'automatic' && (
          <Box>
            <Typography component="label" htmlFor="chat-default-picker" variant="caption" sx={{ display: 'block', mb: 0.5 }}>
              Choose {draftMode}
            </Typography>
            <Autocomplete
              id="chat-default-picker"
              options={visibleTargets}
              loading={isPickerLoading}
              disabled={isSaving || Boolean(pickerError)}
              value={null}
              inputValue={pickerQuery}
              onInputChange={(_event, value) => setPickerQuery(value)}
              onChange={(_event, target) => {
                if (target) void save(updateForTarget(target))
              }}
              getOptionLabel={(option) => option.display_name}
              isOptionEqualToValue={(option, value) => option.id === value.id && option.kind === value.kind}
              filterOptions={(options, state) => {
                const query = state.inputValue.trim().toLocaleLowerCase()
                if (!query) return options
                return options.filter((target) =>
                  [target.display_name, target.description, target.category]
                    .filter(Boolean)
                    .some((value) => value!.toLocaleLowerCase().includes(query)),
                )
              }}
              noOptionsText={
                visibleTargets.length === 0
                  ? draftMode === 'flow'
                    ? 'No flows are available to you yet. Create a flow in Agent Studio.'
                    : 'No agents are available to you.'
                  : `No ${draftMode}s match “${pickerQuery}”. Try a name or category.`
              }
              renderOption={(props, option) => (
                <li {...props} key={`${option.kind}-${option.id}`}>
                  <Box sx={{ minWidth: 0 }}>
                    <Typography variant="body2">{option.display_name}</Typography>
                    {(option.category || option.description) && (
                      <Typography
                        variant="caption"
                        sx={{
                          color: "text.secondary",
                          display: 'block'
                        }}>
                        {[modeLabel[option.kind], option.category, option.description].filter(Boolean).join(' · ')}
                      </Typography>
                    )}
                  </Box>
                </li>
              )}
              renderInput={(params) => (
                <TextField
                  {...params}
                  placeholder={`Search ${draftMode}s`}
                  slotProps={{
                    ...params.slotProps,

                    input: {
                      ...params.slotProps.input,
                      endAdornment: (
                        <>
                          {isPickerLoading ? <CircularProgress color="inherit" size={18} /> : null}
                          {params.slotProps.input.endAdornment}
                        </>
                      ),
                    },

                    htmlInput: { ...params.slotProps.htmlInput, 'aria-label': `Choose ${draftMode}` }
                  }} />
              )}
            />
          </Box>
        )}

        {pickerError && (
          <Alert severity="error" action={<Button color="inherit" onClick={() => void loadTargets()} sx={{ minHeight: 44 }}>Try again</Button>}>
            {pickerError}
          </Alert>
        )}
        {saveError && (
          <Alert
            severity="error"
            role="alert"
            action={failedUpdate && (
              <Button color="inherit" onClick={() => void save(failedUpdate)} sx={{ minHeight: 44 }}>
                Try again
              </Button>
            )}
          >
            {saveError}
          </Alert>
        )}
        <Typography
          aria-live="polite"
          variant="caption"
          sx={{
            color: "text.secondary",
            minHeight: '1.25em'
          }}>
          {isSaving ? 'Saving chat default…' : savedMessage}
        </Typography>
      </Stack>

      <Dialog open={helpOpen} onClose={() => setHelpOpen(false)} aria-labelledby="chat-default-help-title">
        <DialogTitle id="chat-default-help-title">About chat default</DialogTitle>
        <DialogContent>
          <Typography>
            Your typed chat message remains the request. This setting only chooses who handles future chat requests.
            If you have an agent default and run a flow manually, Automatic handles new messages in that conversation until you select a default again.
            You can change or clear it at any time. Selecting an agent or flow does not grant access.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setHelpOpen(false)} sx={{ minHeight: 44 }}>Close</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

export default ChatDefault
