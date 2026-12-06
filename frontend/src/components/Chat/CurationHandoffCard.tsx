import { Link as RouterLink, useInRouterContext } from 'react-router-dom'
import {
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import OpenInNewIcon from '@mui/icons-material/OpenInNew'
import RateReviewIcon from '@mui/icons-material/RateReview'

export interface CurationHandoffInfo {
  reviewSessionIds: string[]
  adapterKeys: string[]
  documentId?: string | null
}

interface CurationHandoffCardProps {
  handoff: CurationHandoffInfo
  cardTestId?: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function readString(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : null
}

function readNonEmptyStringArray(value: unknown, dedupe: boolean): string[] {
  if (!Array.isArray(value)) {
    return []
  }

  const values: string[] = []
  const seen = new Set<string>()
  for (const item of value) {
    const normalized = readString(item)
    if (!normalized) {
      continue
    }
    if (dedupe) {
      if (seen.has(normalized)) {
        continue
      }
      seen.add(normalized)
    }
    values.push(normalized)
  }
  return values
}

function formatAdapterLabel(adapterKey: string): string {
  return adapterKey
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (char) => char.toUpperCase())
}

export function extractCurationHandoff(value: unknown): CurationHandoffInfo | null {
  if (!isRecord(value)) {
    return null
  }

  const candidates: Array<Record<string, unknown>> = []
  if (isRecord(value.curation_handoff)) {
    candidates.push(value.curation_handoff)
  }
  if (isRecord(value.curationHandoff)) {
    candidates.push(value.curationHandoff)
  }
  if (isRecord(value.details)) {
    candidates.push(value.details)
  }
  if (isRecord(value.data)) {
    candidates.push(value.data)
  }
  candidates.push(value)

  for (const candidate of candidates) {
    const rawSessionIds = candidate.review_session_ids ?? candidate.reviewSessionIds
    const reviewSessionIds = readNonEmptyStringArray(rawSessionIds, true)
    if (reviewSessionIds.length === 0) {
      continue
    }

    const rawAdapterKeys = candidate.adapter_keys ?? candidate.adapterKeys
    const adapterKeys = readNonEmptyStringArray(rawAdapterKeys, false)
    const documentId = readString(candidate.document_id ?? candidate.documentId)

    return {
      reviewSessionIds,
      adapterKeys,
      ...(documentId ? { documentId } : {}),
    }
  }

  return null
}

function getSessionLinkLabel(adapterKey: string | undefined, index: number): string {
  if (adapterKey) {
    return `Open ${formatAdapterLabel(adapterKey)} Review`
  }
  return `Open Review Session ${index + 1}`
}

function buildHandoffSummary(handoff: CurationHandoffInfo, uniqueAdapters: string[]): string {
  const sessionCount = handoff.reviewSessionIds.length
  if (sessionCount === 1) {
    if (uniqueAdapters.length === 1) {
      return `1 review session prepared for ${formatAdapterLabel(uniqueAdapters[0])}.`
    }
    return '1 review session prepared.'
  }

  return `${sessionCount} review sessions are ready for curation review.`
}

function CurationHandoffCard({
  handoff,
  cardTestId = 'curation-handoff-card',
}: CurationHandoffCardProps) {
  const theme = useTheme()
  const inRouter = useInRouterContext()

  if (handoff.reviewSessionIds.length === 0) {
    return null
  }

  const accentColor = theme.palette.mode === 'dark'
    ? theme.palette.success.light
    : theme.palette.success.dark
  const isSingleSession = handoff.reviewSessionIds.length === 1
  const uniqueAdapters = [...new Set(handoff.adapterKeys)]
  const hasPerSessionAdapterLabels =
    handoff.adapterKeys.length === handoff.reviewSessionIds.length

  const linkProps = (path: string) => (
    inRouter
      ? { component: RouterLink, to: path }
      : { component: 'a' as const, href: path }
  )

  return (
    <Card
      data-testid={cardTestId}
      sx={{
        mt: 1,
        mb: 0.5,
        backgroundColor: theme.palette.mode === 'dark'
          ? alpha(theme.palette.success.main, 0.12)
          : alpha(theme.palette.success.main, 0.06),
        border: `1px solid ${alpha(theme.palette.success.main, theme.palette.mode === 'dark' ? 0.36 : 0.32)}`,
        borderRadius: 2,
        boxShadow: 'none',
      }}
    >
      <CardContent sx={{ py: 1.5, px: 2, '&:last-child': { pb: 1.5 } }}>
        <Stack spacing={1.25}>
          <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5 }}>
            <Box
              sx={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                width: 36,
                height: 36,
                borderRadius: 1,
                flexShrink: 0,
                backgroundColor: alpha(theme.palette.success.main, 0.16),
              }}
            >
              <RateReviewIcon sx={{ color: accentColor, fontSize: 20 }} />
            </Box>

            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography
                variant="subtitle2"
                sx={{ fontWeight: 600, color: 'text.primary', lineHeight: 1.3 }}
              >
                Ready in Curation Review
              </Typography>
              <Typography
                variant="body2"
                sx={{ color: 'text.secondary', mt: 0.25 }}
              >
                {buildHandoffSummary(handoff, uniqueAdapters)}
              </Typography>

              {uniqueAdapters.length > 0 && (
                <Stack
                  direction="row"
                  spacing={0.75}
                  useFlexGap
                  sx={{ flexWrap: 'wrap', mt: 0.75 }}
                >
                  {uniqueAdapters.map((adapterKey) => (
                    <Chip
                      key={adapterKey}
                      label={formatAdapterLabel(adapterKey)}
                      size="small"
                      sx={{
                        height: 22,
                        fontSize: '0.72rem',
                        fontWeight: 500,
                        backgroundColor: alpha(theme.palette.success.main, 0.14),
                        color: accentColor,
                      }}
                    />
                  ))}
                </Stack>
              )}
            </Box>
          </Box>

          <Stack
            direction="row"
            spacing={1}
            useFlexGap
            sx={{ flexWrap: 'wrap', alignItems: 'center' }}
          >
            {isSingleSession ? (
              <Button
                {...linkProps(`/curation/${encodeURIComponent(handoff.reviewSessionIds[0])}`)}
                variant="contained"
                color="success"
                size="small"
                endIcon={<OpenInNewIcon fontSize="small" />}
                sx={{ textTransform: 'none', fontWeight: 600 }}
              >
                Open in Curation Review
              </Button>
            ) : (
              <>
                {handoff.reviewSessionIds.map((sessionId, index) => (
                  <Button
                    key={sessionId}
                    {...linkProps(`/curation/${encodeURIComponent(sessionId)}`)}
                    variant="contained"
                    color="success"
                    size="small"
                    endIcon={<OpenInNewIcon fontSize="small" />}
                    sx={{ textTransform: 'none', fontWeight: 600 }}
                  >
                    {getSessionLinkLabel(
                      hasPerSessionAdapterLabels ? handoff.adapterKeys[index] : undefined,
                      index,
                    )}
                  </Button>
                ))}
                <Button
                  {...linkProps('/curation')}
                  variant="outlined"
                  color="success"
                  size="small"
                  sx={{ textTransform: 'none', fontWeight: 500 }}
                >
                  Open Curation Queue
                </Button>
              </>
            )}
          </Stack>
        </Stack>
      </CardContent>
    </Card>
  )
}

export default CurationHandoffCard
