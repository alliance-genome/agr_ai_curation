import { useState } from 'react'
import WarningAmberOutlinedIcon from '@mui/icons-material/WarningAmberOutlined'
import { Alert, Box, Button, Stack, Typography, type SxProps, type Theme } from '@mui/material'

import {
  omittedSheetDetailLine,
  omittedSheetsSummaryNote,
  viewerOmittedSheetsHeading,
  type WorkbookSheetSummaryDisplay,
} from './paperFileReasonText'

const MAX_INLINE_DETAIL_LINES = 2

export interface OmittedSheetsNoteProps {
  summary: WorkbookSheetSummaryDisplay | null | undefined
  /** `inline` for compact file-list rows; `banner` for the document viewer / upload confirmation. */
  variant?: 'inline' | 'banner'
  sx?: SxProps<Theme>
}

/**
 * Curator-plain omitted-worksheet note for partly-included spreadsheet workbooks.
 * Auto-hides when no worksheets were skipped.
 */
export function OmittedSheetsNote({
  summary,
  variant = 'inline',
  sx,
}: OmittedSheetsNoteProps) {
  const [expanded, setExpanded] = useState(false)
  const summaryText = omittedSheetsSummaryNote(summary)
  if (!summary || summaryText === null) {
    return null
  }

  const detailLines = summary.omitted_sheets.map((sheet) =>
    omittedSheetDetailLine(sheet, summary.total_sheets),
  )

  if (variant === 'banner') {
    const heading = viewerOmittedSheetsHeading(summary) ?? summaryText
    return (
      <Alert
        severity="warning"
        variant="outlined"
        data-testid="omitted-sheets-banner"
        sx={[
          { mb: 1.5, py: 0.5 },
          ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
        ]}
      >
        <Typography variant="body2" sx={{ fontWeight: 600 }}>
          {heading}
        </Typography>
        <Box
          component="ul"
          sx={{ m: 0, mt: 0.5, pl: 2.25 }}
        >
          {detailLines.map((line, index) => (
            <Typography
              component="li"
              key={`${summary.omitted_sheets[index]!.index}-${index}`}
              variant="caption"
              color="text.secondary"
              sx={{ display: 'list-item' }}
            >
              {line}
            </Typography>
          ))}
        </Box>
      </Alert>
    )
  }

  const hasHiddenDetails = detailLines.length > MAX_INLINE_DETAIL_LINES
  const visibleDetails = expanded ? detailLines : detailLines.slice(0, MAX_INLINE_DETAIL_LINES)
  const remainingCount = detailLines.length - MAX_INLINE_DETAIL_LINES

  return (
    <Stack
      spacing={0.25}
      data-testid="omitted-sheets-note"
      sx={[
        { mt: 0.25 },
        ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
      ]}
    >
      <Box
        sx={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 0.5,
          color: (theme) => (
            theme.palette.mode === 'dark'
              ? theme.palette.warning.light
              : theme.palette.warning.dark
          ),
        }}
      >
        <WarningAmberOutlinedIcon
          aria-hidden="true"
          sx={{ fontSize: '1rem', flexShrink: 0 }}
        />
        <Typography
          component="span"
          variant="body2"
          sx={{ fontWeight: 500, color: 'inherit' }}
        >
          {summaryText}
        </Typography>
      </Box>
      {visibleDetails.map((line, index) => (
        <Typography
          key={`${summary.omitted_sheets[index]!.index}-${index}`}
          variant="caption"
          color="text.secondary"
          sx={{ display: 'block' }}
        >
          {line}
        </Typography>
      ))}
      {hasHiddenDetails ? (
        <Box>
          <Button
            size="small"
            variant="text"
            aria-expanded={expanded}
            onClick={() => setExpanded((prev) => !prev)}
            sx={{
              p: 0,
              minWidth: 'auto',
              minHeight: '1.5rem',
              fontSize: '0.75rem',
              lineHeight: 1.4,
              verticalAlign: 'baseline',
            }}
          >
            {expanded
              ? 'Show fewer skipped sheets'
              : `Show ${remainingCount.toLocaleString('en-US')} more skipped ${remainingCount === 1 ? 'sheet' : 'sheets'}`}
          </Button>
        </Box>
      ) : null}
    </Stack>
  )
}
