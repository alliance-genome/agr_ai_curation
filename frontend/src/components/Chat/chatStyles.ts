import type { CSSProperties } from 'react'

import { alpha } from '@mui/material/styles'
import type { Theme } from '@mui/material/styles'

import type { ChatCssVariables, ChatNoticeTone } from './types'

function getNoticeColor(theme: Theme, tone: ChatNoticeTone): string {
  const contrastScale = theme.palette.mode === 'dark' ? 'light' : 'dark'

  switch (tone) {
    case 'success':
      return theme.palette.success[contrastScale]
    case 'error':
      return theme.palette.error[contrastScale]
    case 'warning':
      return theme.palette.warning[contrastScale]
    case 'info':
      return theme.palette.info[contrastScale]
  }
}

export function buildAssistantNoticeStyle(theme: Theme, tone: ChatNoticeTone): CSSProperties {
  const color = getNoticeColor(theme, tone)
  const textColor = theme.palette.secondary.contrastText

  return {
    border: `1px solid ${alpha(textColor, 0.32)}`,
    borderLeft: `3px solid ${alpha(color, 0.9)}`,
    background: alpha(theme.palette.common.black, theme.palette.mode === 'dark' ? 0.2 : 0.18),
    color: textColor,
  }
}

export function buildChatCssVariables(theme: Theme): ChatCssVariables {
  const isDark = theme.palette.mode === 'dark'
  const actionBaseColor = isDark ? theme.palette.common.white : theme.palette.text.primary

  return {
    '--chat-text-primary': theme.palette.text.primary,
    '--chat-text-secondary': theme.palette.text.secondary,
    '--chat-divider': theme.palette.divider,
    '--chat-subtle-divider': theme.palette.divider,
    '--chat-user-bg': isDark ? theme.palette.grey[800] : theme.palette.grey[100],
    '--chat-user-color': theme.palette.text.primary,
    '--chat-assistant-bg': theme.palette.secondary.main,
    '--chat-assistant-color': theme.palette.secondary.contrastText,
    '--chat-message-shadow': `0 1px 3px ${alpha(theme.palette.common.black, isDark ? 0.28 : 0.12)}`,
    '--chat-action-solid-bg': theme.palette.background.paper,
    '--chat-action-border': alpha(actionBaseColor, isDark ? 0.2 : 0.18),
    '--chat-action-hover-bg': alpha(actionBaseColor, isDark ? 0.18 : 0.1),
    '--chat-input-focus-border': theme.palette.primary.main,
    '--chat-empty-color': alpha(theme.palette.text.primary, isDark ? 0.5 : 0.52),
    '--chat-scrollbar-track': alpha(theme.palette.text.primary, isDark ? 0.05 : 0.08),
    '--chat-scrollbar-thumb': alpha(theme.palette.text.primary, isDark ? 0.15 : 0.22),
    '--chat-scrollbar-thumb-hover': alpha(theme.palette.text.primary, isDark ? 0.25 : 0.32),
  }
}
