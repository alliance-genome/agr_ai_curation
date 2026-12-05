import { useState } from 'react'

import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded'
import KeyboardArrowDownRoundedIcon from '@mui/icons-material/KeyboardArrowDownRounded'
import KeyboardArrowUpRoundedIcon from '@mui/icons-material/KeyboardArrowUpRounded'
import WarningAmberRoundedIcon from '@mui/icons-material/WarningAmberRounded'
import { Box, Button, Stack, Typography } from '@mui/material'
import { alpha } from '@mui/material/styles'

export interface WorkspaceNoticeItem {
  id: string
  severity: 'error' | 'warning'
  label?: string
  message: string
  detailNote?: string
}

export interface WorkspaceNoticeStripProps {
  notices: readonly WorkspaceNoticeItem[]
}

export default function WorkspaceNoticeStrip({ notices }: WorkspaceNoticeStripProps) {
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null)

  if (notices.length === 0) {
    return null
  }

  const hasError = notices.some((notice) => notice.severity === 'error')
  const isSingle = notices.length === 1
  const expanded = !isSingle && (userExpanded ?? hasError)
  const firstNotice = notices[0]!

  return (
    <Box
      data-testid="workspace-notice-strip"
      role="alert"
      sx={(theme) => {
        const accent = hasError ? theme.palette.error.main : theme.palette.warning.main
        return {
          display: 'flex',
          flexDirection: 'column',
          borderBottom: `1px solid ${alpha(accent, 0.3)}`,
          backgroundColor: alpha(accent, theme.palette.mode === 'dark' ? 0.14 : 0.1),
          flexShrink: 0,
        }
      }}
    >
      <Stack
        direction="row"
        spacing={1}
        sx={{
          alignItems: 'center',
          justifyContent: 'space-between',
          px: 1.75,
          py: 0.75,
          minHeight: 34,
        }}
      >
        <Stack
          direction="row"
          spacing={0.875}
          sx={{
            alignItems: 'center',
            minWidth: 0,
            flex: 1,
          }}
        >
          {hasError ? (
            <ErrorOutlineRoundedIcon sx={{ fontSize: 16, color: 'error.main', flexShrink: 0 }} />
          ) : (
            <WarningAmberRoundedIcon sx={{ fontSize: 16, color: 'warning.main', flexShrink: 0 }} />
          )}
          <Typography
            sx={(theme) => ({
              fontSize: '0.75rem',
              lineHeight: 1.4,
              color: hasError
                ? (theme.palette.mode === 'dark' ? theme.palette.error.light : theme.palette.error.dark)
                : (theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark),
              minWidth: 0,
            })}
          >
            {isSingle ? (
              <>
                {firstNotice.label ? <strong>{firstNotice.label}: </strong> : null}
                {firstNotice.message}
              </>
            ) : (
              <>
                <strong>{notices.length} notices:</strong>{' '}
                {notices.map((notice) => notice.label ?? notice.message).join(' · ')}
              </>
            )}
          </Typography>
        </Stack>

        {!isSingle ? (
          <Button
            aria-expanded={expanded}
            endIcon={expanded
              ? <KeyboardArrowUpRoundedIcon sx={{ fontSize: 15 }} />
              : <KeyboardArrowDownRoundedIcon sx={{ fontSize: 15 }} />}
            onClick={() => setUserExpanded((current) => !(current ?? hasError))}
            size="small"
            variant="outlined"
            sx={(theme) => ({
              height: 24,
              px: 1,
              flexShrink: 0,
              borderRadius: '5px',
              borderColor: theme.palette.divider,
              backgroundColor: theme.palette.background.paper,
              color: theme.palette.text.primary,
              fontSize: '0.6875rem',
              fontWeight: 500,
              textTransform: 'none',
            })}
          >
            Details
          </Button>
        ) : null}
      </Stack>

      {isSingle && firstNotice.detailNote ? (
        <Typography
          sx={{
            px: 4.75,
            pb: 0.75,
            fontSize: '0.6875rem',
            color: 'text.secondary',
          }}
        >
          {firstNotice.detailNote}
        </Typography>
      ) : null}

      {expanded ? (
        <Stack
          data-testid="workspace-notice-details"
          spacing={0.75}
          sx={(theme) => ({
            px: 1.75,
            py: 1,
            borderTop: `1px solid ${theme.palette.divider}`,
            backgroundColor: theme.palette.mode === 'dark'
              ? alpha(theme.palette.common.black, 0.2)
              : theme.palette.background.paper,
          })}
        >
          {notices.map((notice) => (
            <Stack key={notice.id} spacing={0.25}>
              <Typography sx={{ fontSize: '0.75rem', color: 'text.primary', lineHeight: 1.4 }}>
                {notice.label ? <strong>{notice.label}: </strong> : null}
                {notice.message}
              </Typography>
              {notice.detailNote ? (
                <Typography sx={{ fontSize: '0.6875rem', color: 'text.secondary' }}>
                  {notice.detailNote}
                </Typography>
              ) : null}
            </Stack>
          ))}
        </Stack>
      ) : null}
    </Box>
  )
}
