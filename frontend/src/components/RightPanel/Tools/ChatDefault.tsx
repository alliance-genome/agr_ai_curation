import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
import { useAuth } from '@/contexts/AuthContext'
import {
  ChatRoutePreferenceApiError,
  clearChatRoutePreference,
  fetchChatRoutePreference,
  fetchChatRouteTargets,
  getChatRoutePreferenceAuthGeneration,
  getChatRoutePreferenceVersion,
  saveChatRoutePreference,
  subscribeChatRoutePreference,
  type ChatRouteMode,
  type ChatRoutePreference,
  type ChatRoutePreferenceUpdate,
  type ChatRouteTarget,
} from '@/services/chatRoutePreferenceService'

const modeLabel: Record<ChatRouteMode, string> = {
  automatic: 'Automatic',
  agent: 'Agent',
  flow: 'Flow',
}

function preferenceSummary(preference: ChatRoutePreference): string {
  if (preference.mode === 'automatic') return 'Automatic routing'
  const label = preference.target?.display_name ?? 'Unavailable selection'
  return `${modeLabel[preference.mode]} · ${label}`
}

function updateForTarget(target: ChatRouteTarget): ChatRoutePreferenceUpdate {
  return target.kind === 'agent'
    ? { mode: 'agent', agent_id: target.id, flow_id: null }
    : { mode: 'flow', agent_id: null, flow_id: target.id }
}

const ChatDefault: React.FC = () => {
  const theme = useTheme()
  const { user } = useAuth()
  const userId = user?.uid ?? null
  const [loadedUserId, setLoadedUserId] = useState<string | null>(userId)
  const [confirmed, setConfirmed] = useState<ChatRoutePreference | null>(null)
  const [draftMode, setDraftMode] = useState<ChatRouteMode>('automatic')
  const [targets, setTargets] = useState<ChatRouteTarget[] | null>(null)
  const [isLoading, setIsLoading] = useState(Boolean(userId))
  const [isPickerLoading, setIsPickerLoading] = useState(false)
  const [isSaving, setIsSaving] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [pickerError, setPickerError] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [failedUpdate, setFailedUpdate] = useState<ChatRoutePreferenceUpdate | 'automatic' | null>(null)
  const [savedMessage, setSavedMessage] = useState('')
  const [helpOpen, setHelpOpen] = useState(false)
  const [pickerQuery, setPickerQuery] = useState('')
  const mountedRef = useRef(true)
  const savingRef = useRef(false)
  const confirmedRef = useRef<ChatRoutePreference | null>(null)
  const loadRequestSeqRef = useRef(0)
  const targetsRequestSeqRef = useRef(0)
  const saveRequestSeqRef = useRef(0)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const loadPreference = useCallback(async () => {
    if (!userId) {
      loadRequestSeqRef.current += 1
      setIsLoading(false)
      setLoadError(null)
      return
    }
    const requestSeq = loadRequestSeqRef.current + 1
    loadRequestSeqRef.current = requestSeq
    const requestVersion = getChatRoutePreferenceVersion(userId)
    const requestAuthGeneration = getChatRoutePreferenceAuthGeneration()
    setIsLoading(true)
    setLoadError(null)
    try {
      const result = await fetchChatRoutePreference(userId)
      if (
        !mountedRef.current
        || loadRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceVersion(userId) !== requestVersion
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      const hadConfirmed = confirmedRef.current !== null
      confirmedRef.current = result
      setConfirmed(result)
      if (!hadConfirmed) {
        setDraftMode(result.mode)
      }
    } catch (error) {
      if (
        !mountedRef.current
        || loadRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceVersion(userId) !== requestVersion
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
        || confirmedRef.current !== null
      ) {
        return
      }
      setLoadError(error instanceof Error ? error.message : 'Could not load your chat default.')
    } finally {
      if (mountedRef.current && loadRequestSeqRef.current === requestSeq) {
        setIsLoading(false)
      }
    }
  }, [userId])

  useEffect(() => {
    if (!userId) {
      return undefined
    }
    return subscribeChatRoutePreference(userId, (nextPreference, source) => {
      const hadConfirmed = confirmedRef.current !== null
      confirmedRef.current = nextPreference
      setConfirmed(nextPreference)
      setLoadError(null)
      setIsLoading(false)
      if (source === 'mutation' || !hadConfirmed) {
        setDraftMode(nextPreference.mode)
        if (!savingRef.current) {
          setPickerQuery('')
          setSaveError(null)
          setFailedUpdate(null)
          setSavedMessage('')
        }
      }
    })
  }, [userId])

  useEffect(() => {
    loadRequestSeqRef.current += 1
    targetsRequestSeqRef.current += 1
    saveRequestSeqRef.current += 1
    confirmedRef.current = null
    savingRef.current = false
    setLoadedUserId(userId)
    setConfirmed(null)
    setDraftMode('automatic')
    setTargets(null)
    setIsPickerLoading(false)
    setIsSaving(false)
    setLoadError(null)
    setPickerError(null)
    setSaveError(null)
    setFailedUpdate(null)
    setSavedMessage('')
    setPickerQuery('')
    void loadPreference()
  }, [loadPreference, userId])

  const loadTargets = useCallback(async () => {
    if (!userId) {
      targetsRequestSeqRef.current += 1
      setIsPickerLoading(false)
      setPickerError(null)
      return
    }
    const requestSeq = targetsRequestSeqRef.current + 1
    targetsRequestSeqRef.current = requestSeq
    const requestAuthGeneration = getChatRoutePreferenceAuthGeneration()
    setIsPickerLoading(true)
    setPickerError(null)
    try {
      const result = await fetchChatRouteTargets()
      if (
        !mountedRef.current
        || targetsRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      setTargets(result)
    } catch (error) {
      if (
        !mountedRef.current
        || targetsRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      setPickerError(error instanceof Error ? error.message : 'Could not load chat default choices.')
    } finally {
      if (mountedRef.current && targetsRequestSeqRef.current === requestSeq) {
        setIsPickerLoading(false)
      }
    }
  }, [userId])

  useEffect(() => {
    if (
      userId
      && loadedUserId === userId
      && draftMode !== 'automatic'
      && targets === null
      && !isPickerLoading
      && !pickerError
    ) {
      void loadTargets()
    }
  }, [draftMode, isPickerLoading, loadTargets, loadedUserId, pickerError, targets, userId])

  const save = useCallback(async (update: ChatRoutePreferenceUpdate | 'automatic') => {
    if (!userId || savingRef.current) return
    const requestSeq = saveRequestSeqRef.current + 1
    saveRequestSeqRef.current = requestSeq
    const requestAuthGeneration = getChatRoutePreferenceAuthGeneration()
    savingRef.current = true
    setIsSaving(true)
    setSaveError(null)
    setSavedMessage('')
    try {
      const result = update === 'automatic'
        ? await clearChatRoutePreference(userId)
        : await saveChatRoutePreference(userId, update)
      if (
        !mountedRef.current
        || saveRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      confirmedRef.current = result
      setConfirmed(result)
      setDraftMode(result.mode)
      setPickerQuery('')
      setFailedUpdate(null)
      setSavedMessage(`Saved: ${preferenceSummary(result)}`)
    } catch (error) {
      if (
        !mountedRef.current
        || saveRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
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
      setDraftMode(confirmedRef.current?.mode ?? 'automatic')
    } finally {
      if (mountedRef.current && saveRequestSeqRef.current === requestSeq) {
        savingRef.current = false
        setIsSaving(false)
      }
    }
  }, [userId])

  const visibleTargets = useMemo(
    () => (targets ?? []).filter((target) => target.kind === draftMode && target.available),
    [draftMode, targets],
  )

  const handleModeChange = (_event: React.MouseEvent<HTMLElement>, nextMode: ChatRouteMode | null) => {
    if (nextMode === null || isSaving) return
    setSaveError(null)
    setFailedUpdate(null)
    setSavedMessage('')
    setPickerQuery('')
    if (nextMode === 'automatic') {
      void save('automatic')
      return
    }
    setDraftMode(nextMode)
  }

  if (!userId) {
    return null
  }

  if (isLoading || loadedUserId !== userId) {
    return (
      <Box aria-label="Loading chat default" sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
        <CircularProgress size={24} />
      </Box>
    )
  }

  if (loadError || !confirmed) {
    return (
      <Alert
        severity="error"
        action={<Button color="inherit" onClick={() => void loadPreference()} sx={{ minHeight: 44 }}>Try again</Button>}
      >
        {loadError ?? 'Could not load your chat default.'}
      </Alert>
    )
  }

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
            Follow-up questions in a chat where you ran a saved flow from Tools always use Automatic routing so you
            can ask about that flow&apos;s results. You can change or clear it at any time. Selecting an agent or flow
            does not grant access.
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
