import { useEffect, type ChangeEvent, type KeyboardEvent, type RefObject } from 'react'

import SendRoundedIcon from '@mui/icons-material/SendRounded'
import { Alert, Box, Button, IconButton, Typography } from '@mui/material'
import { alpha } from '@mui/material/styles'
import { preferenceSummary, useChatRoutePreference } from '@/hooks/useChatRoutePreference'

function ChatDefaultBanner() {
  const { preference, isSaving, save } = useChatRoutePreference()
  const confirmed = preference.data
  const { reset } = save
  // A change in Tools supersedes any error from clearing the previous pin.
  useEffect(() => reset(), [confirmed, reset])

  if (!confirmed && preference.isError) {
    return (
      <Alert
        severity="error"
        action={<Button color="inherit" onClick={() => void preference.refetch()}>Try again</Button>}
      >
        Could not load your chat default.
      </Alert>
    )
  }
  if (!confirmed || confirmed.mode === 'automatic') return null

  return (
    <Box
      role="status"
      sx={(theme) => ({
        px: 2, py: 0.5, display: 'flex', alignItems: 'center', flexWrap: 'wrap', columnGap: 1,
        backgroundColor: alpha(theme.palette.primary.main, theme.palette.action.hoverOpacity),
        borderTop: `1px solid ${theme.palette.divider}`,
      })}
    >
      <Box sx={{ flex: '1 1 12rem', minWidth: 0, overflowWrap: 'anywhere' }}>
        <Typography variant="body2">
          Chat default · <strong>{preferenceSummary(confirmed)}</strong>
        </Typography>
        {confirmed.status === 'unavailable' && (
          <Typography variant="caption" sx={{ color: 'warning.main' }}>This selection is unavailable.</Typography>
        )}
        {confirmed.mode === 'agent' && (
          <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block' }}>
            After a manual flow run, Automatic handles this conversation until you choose a default again.
          </Typography>
        )}
        {save.isError && (
          <Typography role="alert" variant="body2" color="error">We couldn&apos;t clear your chat default.</Typography>
        )}
      </Box>
      <Button disabled={isSaving} onClick={() => save.mutate('automatic')} sx={{ textTransform: 'none' }}>
        Switch to Automatic
      </Button>
    </Box>
  )
}

interface ChatComposerProps {
  textareaRef: RefObject<HTMLTextAreaElement>
  inputMessage: string
  isLoading: boolean
  isReadingSelectionEmpty?: boolean
  readingFilesError?: string | null
  onInputChange: (event: ChangeEvent<HTMLTextAreaElement>) => void
  onKeyPress: (event: KeyboardEvent<HTMLTextAreaElement>) => void
  onSendMessage: () => void
}

function ChatComposer({
  textareaRef,
  inputMessage,
  isLoading,
  isReadingSelectionEmpty = false,
  readingFilesError = null,
  onInputChange,
  onKeyPress,
  onSendMessage,
}: ChatComposerProps) {
  const isReadingBlocked = isReadingSelectionEmpty || Boolean(readingFilesError)
  const isSendDisabled = isLoading || isReadingBlocked || !inputMessage.trim()
  const readingWarningMessage = isReadingSelectionEmpty
    ? 'Select at least one file in Reading to continue.'
    : readingFilesError
      ? 'Unable to load files for Reading. Retry in the chat header to continue.'
      : null

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        flexShrink: 0,
      }}
    >
      <ChatDefaultBanner />
      {readingWarningMessage ? (
        <Alert
          severity="warning"
          sx={(theme) => ({
            borderRadius: 0,
            py: 0.375,
            px: 2,
            borderTop: `1px solid ${alpha(theme.palette.warning.main, 0.35)}`,
            backgroundColor: alpha(
              theme.palette.warning.main,
              theme.palette.mode === 'dark' ? 0.14 : 0.1,
            ),
            color: theme.palette.mode === 'dark'
              ? theme.palette.warning.light
              : theme.palette.warning.dark,
            fontSize: '0.8125rem',
            fontWeight: 500,
            '& .MuiAlert-icon': { fontSize: 18, py: 0.25, mr: 1 },
            '& .MuiAlert-message': { py: 0.25 },
          })}
        >
          {readingWarningMessage}
        </Alert>
      ) : null}

      <Box
        sx={(theme) => ({
          px: 2,
          py: 1.5,
          borderTop: `1px solid ${theme.palette.divider}`,
          display: 'flex',
          gap: 1,
          alignItems: 'flex-end',
          backgroundColor: 'transparent',
          flexShrink: 0,
        })}
      >
        <Box
          component="textarea"
          ref={textareaRef}
          placeholder="Type your message..."
          value={inputMessage}
          onChange={onInputChange}
          onKeyPress={onKeyPress}
          rows={1}
          sx={(theme) => ({
            flex: 1,
            backgroundColor: theme.palette.background.paper,
            color: theme.palette.text.primary,
            border: `1px solid ${alpha(theme.palette.text.primary, theme.palette.mode === 'dark' ? 0.23 : 0.25)}`,
            borderRadius: '8px',
            px: 1.5,
            py: 1,
            resize: 'none',
            minHeight: 42,
            maxHeight: 120,
            overflowY: 'hidden',
            fontFamily: 'inherit',
            fontSize: '0.9375rem',
            lineHeight: 1.5,
            transition: 'border-color 150ms ease',
            '&::placeholder': {
              color: theme.palette.text.secondary,
              opacity: 0.85,
            },
            '&:focus': {
              outline: 'none',
              borderColor: theme.palette.primary.main,
              boxShadow: `0 0 0 2px ${alpha(theme.palette.primary.main, 0.25)}`,
            },
          })}
        />

        <IconButton
          type="button"
          aria-label="Send message"
          onClick={onSendMessage}
          disabled={isSendDisabled}
          sx={(theme) => ({
            width: 40,
            height: 40,
            borderRadius: '50%',
            flexShrink: 0,
            backgroundColor: theme.palette.primary.main,
            color: theme.palette.primary.contrastText,
            transition: 'background-color 150ms ease, transform 150ms ease',
            '&:hover': {
              backgroundColor: theme.palette.primary.dark,
            },
            '&:active': {
              transform: 'scale(0.96)',
            },
            '&.Mui-disabled': {
              backgroundColor: theme.palette.action.disabledBackground,
              color: theme.palette.action.disabled,
            },
            '&:focus-visible': {
              outline: `2px solid ${theme.palette.primary.main}`,
              outlineOffset: 2,
            },
            '@media (hover: none)': {
              width: 44,
              height: 44,
            },
          })}
        >
          <SendRoundedIcon sx={{ fontSize: 18 }} />
        </IconButton>
      </Box>
    </Box>
  )
}

export default ChatComposer
