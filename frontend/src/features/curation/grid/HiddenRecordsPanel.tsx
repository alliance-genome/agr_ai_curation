import ExpandMoreIcon from '@mui/icons-material/ExpandMore'
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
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

export default function HiddenRecordsPanel({
  records,
  defaultExpanded = false,
}: {
  records: CurationHiddenRecord[]
  defaultExpanded?: boolean
}) {
  if (!records.length) {
    return null
  }

  const hasSupportingRows = records.some(
    (record) => record.layout_hidden_by?.field_label?.trim() === 'Supporting reference',
  )

  return (
    <Accordion
      component="section"
      aria-label="Hidden records"
      defaultExpanded={defaultExpanded}
      sx={{ flexShrink: 0, maxHeight: defaultExpanded ? 'none' : '50%', overflowY: 'auto' }}
    >
      <AccordionSummary expandIcon={<ExpandMoreIcon />}>
        Hidden by this flow&apos;s layout ({records.length})
      </AccordionSummary>
      <AccordionDetails>
        <Stack spacing={1.25}>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            These records are hidden by the flow&apos;s Curation window layout and are excluded
            from review progress.
            {hasSupportingRows
              ? ' Clean supporting reference rows still supply their reference links when visible records are submitted.'
              : ''}
            {' '}To change which records appear in future runs, update the layout on the Curation Handoff step.
          </Typography>
          <Stack divider={<Divider flexItem />} spacing={1}>
            {records.map((record) => {
              const label = record.display_label?.trim() || record.candidate_id
              return (
                <Stack
                  key={record.candidate_id}
                  direction={{ xs: 'column', sm: 'row' }}
                  spacing={0.5}
                  sx={{
                    alignItems: { xs: 'flex-start', sm: 'baseline' },
                    justifyContent: 'space-between',
                    py: 0.5,
                  }}
                >
                  <Typography variant="body2" sx={{ fontWeight: 600 }}>
                    {label}
                  </Typography>
                  <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                    {hiddenReasonText(record)}
                  </Typography>
                </Stack>
              )
            })}
          </Stack>
        </Stack>
      </AccordionDetails>
    </Accordion>
  )
}
