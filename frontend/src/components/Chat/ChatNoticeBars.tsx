import { Alert, Button, Stack, TextField, Typography } from '@mui/material'
import { alpha, type SxProps, type Theme } from '@mui/material/styles'

import { tactileButtonSx } from '@/components/common/buttonStyles'

import type { PrepStatus } from './types'

interface ChatNoticeBarsProps {
  prepStatus: PrepStatus | null
  limitNotices: string[]
  refinePrompt: string | null
  refineText: string
  weaviateConnected: boolean
  showCurationDbWarning: boolean
  isLoading?: boolean
  isReadingSelectionEmpty?: boolean
  isReadingBlocked?: boolean
  onRefineTextChange: (value: string) => void
  onRefineSubmit: () => void
  onSendQuickMessage: (text: string) => void
  onDismissRefinePrompt: () => void
}

const compactAlertSx: SxProps<Theme> = (theme) => ({
  py: 0.5,
  px: 1.25,
  borderRadius: '6px',
  fontSize: '0.8125rem',
  lineHeight: 1.4,
  alignItems: 'flex-start',
  border: `1px solid ${theme.palette.divider}`,
  '& .MuiAlert-icon': {
    fontSize: 18,
    py: 0.25,
    mr: 1,
  },
  '& .MuiAlert-message': {
    py: 0.25,
    width: '100%',
    minWidth: 0,
  },
})

function buildToneAlertSx(tone: 'success' | 'info' | 'warning' | 'error'): SxProps<Theme> {
  return (theme) => {
    const paletteColor = theme.palette[tone].main
    const textColor = theme.palette.mode === 'dark'
      ? theme.palette[tone].light
      : theme.palette[tone].dark
    return {
      ...((typeof compactAlertSx === 'function' ? compactAlertSx(theme) : compactAlertSx) as Record<string, unknown>),
      borderColor: alpha(paletteColor, 0.35),
      backgroundColor: alpha(paletteColor, theme.palette.mode === 'dark' ? 0.12 : 0.08),
      color: textColor,
      '& .MuiAlert-icon': {
        fontSize: 18,
        py: 0.25,
        mr: 1,
        color: paletteColor,
      },
    }
  }
}

function ChatNoticeBars({
  prepStatus,
  limitNotices,
  refinePrompt,
  refineText,
  weaviateConnected,
  showCurationDbWarning,
  isLoading = false,
  isReadingSelectionEmpty = false,
  isReadingBlocked = false,
  onRefineTextChange,
  onRefineSubmit,
  onSendQuickMessage,
  onDismissRefinePrompt,
}: ChatNoticeBarsProps) {
  const quickSendDisabled = isLoading || isReadingSelectionEmpty || isReadingBlocked
  const hasAnyNotice = Boolean(
    prepStatus
    || limitNotices.length > 0
    || refinePrompt
    || !weaviateConnected
    || showCurationDbWarning,
  )

  if (!hasAnyNotice) {
    return null
  }

  return (
    <Stack
      data-testid="chat-notice-bars"
      spacing={0.75}
      sx={(theme) => ({
        px: 1.5,
        py: 0.75,
        borderBottom: `1px solid ${theme.palette.divider}`,
        backgroundColor: theme.palette.background.paper,
        flexShrink: 0,
      })}
    >
      {prepStatus && (
        <Alert
          severity={prepStatus.kind}
          role={prepStatus.kind === 'error' ? 'alert' : 'status'}
          sx={buildToneAlertSx(prepStatus.kind)}
        >
          <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: 'inherit' }}>
            {prepStatus.message}
          </Typography>
        </Alert>
      )}

      {limitNotices.length > 0 && (
        <Alert severity="info" role="note" sx={buildToneAlertSx('info')}>
          <Stack spacing={0.25}>
            {limitNotices.map((notice, index) => (
              <Typography key={index} variant="body2" sx={{ fontSize: '0.8125rem', color: 'inherit' }}>
                {notice}
              </Typography>
            ))}
          </Stack>
        </Alert>
      )}

      {refinePrompt && (
        <Alert severity="error" role="alert" sx={buildToneAlertSx('error')}>
          <Stack spacing={1}>
            <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: 'inherit' }}>
              {refinePrompt}
            </Typography>
            <Stack
              direction="row"
              spacing={0.75}
              useFlexGap
              sx={{ flexWrap: 'wrap', alignItems: 'center' }}
            >
              <TextField
                size="small"
                value={refineText}
                onChange={(event) => onRefineTextChange(event.target.value)}
                placeholder="e.g., Use limit 50 and add a species or provider filter"
                slotProps={{
                  htmlInput: {
                    'aria-label': 'Refine query instructions',
                  },
                }}
                sx={{
                  minWidth: 240,
                  flex: '1 1 240px',
                  maxWidth: 360,
                  '& .MuiInputBase-root': {
                    minHeight: 30,
                    fontSize: '0.8125rem',
                    backgroundColor: 'background.paper',
                  },
                  '& .MuiInputBase-input': {
                    py: 0.5,
                    px: 1,
                  },
                }}
              />
              <Button
                type="button"
                variant="contained"
                color="primary"
                size="small"
                disableElevation
                onClick={onRefineSubmit}
                disabled={quickSendDisabled || !refineText.trim()}
              >
                Send
              </Button>
              <Button
                type="button"
                variant="outlined"
                size="small"
                onClick={() => onSendQuickMessage('Use limit 50 and add a species/provider filter.')}
                disabled={quickSendDisabled}
                sx={tactileButtonSx}
              >
                Proceed with limit 50
              </Button>
              <Button
                type="button"
                variant="outlined"
                size="small"
                onClick={() => onSendQuickMessage('Use limit 100 and add a species/provider filter.')}
                disabled={quickSendDisabled}
                sx={tactileButtonSx}
              >
                Proceed with limit 100
              </Button>
              <Button
                type="button"
                variant="text"
                color="inherit"
                size="small"
                onClick={onDismissRefinePrompt}
                sx={{ color: 'text.secondary' }}
              >
                Dismiss
              </Button>
            </Stack>
          </Stack>
        </Alert>
      )}

      {!weaviateConnected && (
        <Alert severity="warning" role="alert" sx={buildToneAlertSx('warning')}>
          <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: 'inherit', fontWeight: 500 }}>
            Weaviate database connection lost - PDF search unavailable
          </Typography>
        </Alert>
      )}

      {showCurationDbWarning && (
        <Alert severity="warning" role="alert" sx={buildToneAlertSx('warning')}>
          <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: 'inherit', fontWeight: 500 }}>
            Curation database connection lost - all database queries unavailable
          </Typography>
        </Alert>
      )}
    </Stack>
  )
}

export default ChatNoticeBars
