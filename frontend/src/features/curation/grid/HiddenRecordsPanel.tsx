import ExpandMoreIcon from '@mui/icons-material/ExpandMore'
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Chip,
  Divider,
  Stack,
  Typography,
} from '@mui/material'

import type { CurationHiddenRecord } from '../types'

function hiddenReasonText(record: CurationHiddenRecord): string {
  const fieldLabel = record.layout_hidden_by?.field_label?.trim()
  const value = record.layout_hidden_by?.value?.trim()
  if (fieldLabel && value) {
    return `${fieldLabel}: ${value}`
  }
  return 'Hidden by flow layout'
}

function validationStatusDisplay(
  record: CurationHiddenRecord,
): { label: string; color: 'error' | 'warning'; summary: string | null } | null {
  const state = record.validation_state?.trim().toLowerCase() ?? ''
  const summary = record.validation_summary?.trim() || null
  if (state === 'blocked' || state === 'error') {
    return { label: 'Unresolved', color: 'error', summary }
  }
  if (state === 'warning' || summary) {
    return { label: 'Needs attention', color: 'warning', summary }
  }
  return null
}

export default function HiddenRecordsPanel({
  records,
  defaultExpanded = false,
  isFlowSession = true,
}: {
  records: CurationHiddenRecord[]
  defaultExpanded?: boolean
  isFlowSession?: boolean
}) {
  if (!records.length) {
    return null
  }

  const hasSupportingRows = records.some(
    (record) => record.layout_hidden_by?.field_label?.trim() === 'Supporting reference',
  )
  const isSupportingOnlyChatSession = !isFlowSession && hasSupportingRows && records.every(
    (record) => record.layout_hidden_by?.field_label?.trim() === 'Supporting reference',
  )
  const hasUnresolvedSupporting = records.some((record) => validationStatusDisplay(record) !== null)

  return (
    <Accordion
      component="section"
      aria-label="Hidden records"
      defaultExpanded={defaultExpanded}
      sx={{ flexShrink: 0, maxHeight: defaultExpanded ? 'none' : '50%', overflowY: 'auto' }}
    >
      <AccordionSummary expandIcon={<ExpandMoreIcon />}>
        {isSupportingOnlyChatSession
          ? `Supporting reference records (${records.length})`
          : `Hidden by this flow's layout (${records.length})`}
      </AccordionSummary>
      <AccordionDetails>
        <Stack spacing={1.25}>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            {isSupportingOnlyChatSession ? (
              hasUnresolvedSupporting
                ? (
                  'These supporting reference records are kept out of the main review table and excluded '
                  + 'from review progress. They remain linked to visible records for submission checks, '
                  + 'and any unresolved status is shown below.'
                )
                : (
                  'These supporting reference records are kept out of the main review table and excluded '
                  + 'from review progress. Clean supporting reference rows still supply their reference '
                  + 'links when visible records are submitted.'
                )
            ) : (
              <>
                These records are hidden by the flow&apos;s Curation window layout and are excluded
                from review progress.
                {hasSupportingRows
                  ? ' Clean supporting reference rows still supply their reference links when visible records are submitted.'
                  : ''}
                {' '}To change which records appear in future runs, update the layout on the Curation Handoff step.
              </>
            )}
          </Typography>
          <Stack divider={<Divider flexItem />} spacing={1}>
            {records.map((record) => {
              const label = record.display_label?.trim() || record.candidate_id
              const validationStatus = validationStatusDisplay(record)
              return (
                <Stack key={record.candidate_id} spacing={0.5} sx={{ py: 0.5 }}>
                  <Stack
                    direction={{ xs: 'column', sm: 'row' }}
                    spacing={0.5}
                    sx={{
                      alignItems: { xs: 'flex-start', sm: 'center' },
                      justifyContent: 'space-between',
                    }}
                  >
                    <Stack direction="row" spacing={1} sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
                      <Typography variant="body2" sx={{ fontWeight: 600 }}>
                        {label}
                      </Typography>
                      {validationStatus ? (
                        <Chip
                          color={validationStatus.color}
                          label={validationStatus.label}
                          size="small"
                          variant="outlined"
                        />
                      ) : null}
                    </Stack>
                    <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                      {hiddenReasonText(record)}
                    </Typography>
                  </Stack>
                  {validationStatus?.summary ? (
                    <Typography
                      variant="caption"
                      sx={{
                        color: validationStatus.color === 'error' ? 'error.main' : 'warning.main',
                      }}
                    >
                      {validationStatus.summary}
                    </Typography>
                  ) : null}
                </Stack>
              )
            })}
          </Stack>
        </Stack>
      </AccordionDetails>
    </Accordion>
  )
}
