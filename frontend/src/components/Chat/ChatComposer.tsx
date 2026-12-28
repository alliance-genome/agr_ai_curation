import type { ChangeEvent, KeyboardEvent, RefObject } from 'react'

import SendRoundedIcon from '@mui/icons-material/SendRounded'
import { Alert, Box, Button, IconButton } from '@mui/material'
import { alpha } from '@mui/material/styles'

import type { ChatRoutePreference } from '@/services/chatRoutePreferenceService'

interface ChatComposerProps {
  textareaRef: RefObject<HTMLTextAreaElement>
  inputMessage: string
  isLoading: boolean
  isReadingSelectionEmpty?: boolean
  readingFilesError?: string | null
  chatRoutePreference?: ChatRoutePreference | null
  chatRouteLoadError?: string | null
  hasExplicitFlowRunInSession?: boolean
  isResettingChatRoute?: boolean
  onResetChatRoute?: () => void
  onRetryChatRouteLoad?: () => void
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
  chatRoutePreference = null,
  chatRouteLoadError = null,
  hasExplicitFlowRunInSession = false,
  isResettingChatRoute = false,
  onResetChatRoute,
  onRetryChatRouteLoad,
  onInputChange,
  onKeyPress,
  onSendMessage,
}: ChatComposerProps) {
  const isReadingBlocked = isReadingSelectionEmpty || Boolean(readingFilesError)
  const isSendDisabled = isLoading || isReadingBlocked || isResettingChatRoute || !inputMessage.trim()
  const readingWarningMessage = isReadingSelectionEmpty
    ? 'Select at least one file in Reading to continue.'
    : readingFilesError
      ? 'Unable to load files for Reading. Retry in the chat header to continue.'
      : null
  const pinnedRoute = (
    chatRoutePreference?.mode === 'agent' || chatRoutePreference?.mode === 'flow'
  )
    ? chatRoutePreference
    : null
  const isPinnedRouteUnavailable = pinnedRoute?.status === 'unavailable'
  const pinnedRouteKindLabel = pinnedRoute?.mode === 'agent' ? 'Agent' : 'Flow'

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        flexShrink: 0,
      }}
    >
      {pinnedRoute ? (
        <Alert
          severity={isPinnedRouteUnavailable ? 'warning' : 'info'}
          role={isPinnedRouteUnavailable ? 'alert' : 'status'}
          data-testid="chat-route-indicator"
          action={onResetChatRoute ? (
            <Button
              type="button"
              size="small"
              color="inherit"
              variant="outlined"
              disabled={isResettingChatRoute}
              onClick={onResetChatRoute}
              sx={{
                whiteSpace: 'nowrap',
                textTransform: 'none',
                fontSize: '0.75rem',
                fontWeight: 600,
                py: 0.25,
                px: 1,
                minHeight: 28,
                borderColor: 'currentColor',
                '@media (hover: none)': {
                  minHeight: 40,
                },
              }}
            >
              {isResettingChatRoute ? 'Switching…' : 'Switch to Automatic'}
            </Button>
          ) : undefined}
          sx={(theme) => {
            const palette = isPinnedRouteUnavailable
              ? theme.palette.warning
              : theme.palette.info
            return {
              borderRadius: 0,
              py: 0.375,
              px: 2,
              alignItems: 'center',
              borderTop: `1px solid ${alpha(palette.main, 0.35)}`,
              backgroundColor: alpha(
                palette.main,
                theme.palette.mode === 'dark' ? 0.14 : 0.1,
              ),
              color: theme.palette.mode === 'dark' ? palette.light : palette.dark,
              fontSize: '0.8125rem',
              fontWeight: 500,
              '& .MuiAlert-icon': { fontSize: 18, py: 0.25, mr: 1 },
              '& .MuiAlert-message': { py: 0.25, minWidth: 0 },
              '& .MuiAlert-action': { pt: 0, alignItems: 'center' },
            }
          }}
        >
          {/* Typed API response validation in chatRoutePreferenceService superseded silent target defaulting. */}
          {isPinnedRouteUnavailable ? 'Chat default unavailable: ' : 'Chat default: '}
          <strong>
            {pinnedRouteKindLabel} · {pinnedRoute.target.display_name}
          </strong>
          {hasExplicitFlowRunInSession
            ? ' — follow-ups in this flow chat use Automatic'
            : null}
        </Alert>
      ) : chatRouteLoadError ? (
        <Alert
          severity="warning"
          role="alert"
          data-testid="chat-route-load-error"
          action={onRetryChatRouteLoad ? (
            <Button
              type="button"
              size="small"
              color="inherit"
              variant="outlined"
              onClick={onRetryChatRouteLoad}
              sx={{
                whiteSpace: 'nowrap',
                textTransform: 'none',
                fontSize: '0.75rem',
                fontWeight: 600,
                py: 0.25,
                px: 1,
                minHeight: 28,
                borderColor: 'currentColor',
                '@media (hover: none)': {
                  minHeight: 40,
                },
              }}
            >
              Retry
            </Button>
          ) : undefined}
          sx={(theme) => ({
            borderRadius: 0,
            py: 0.375,
            px: 2,
            alignItems: 'center',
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
            '& .MuiAlert-message': { py: 0.25, minWidth: 0 },
            '& .MuiAlert-action': { pt: 0, alignItems: 'center' },
          })}
        >
          {chatRouteLoadError}
        </Alert>
      ) : null}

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
