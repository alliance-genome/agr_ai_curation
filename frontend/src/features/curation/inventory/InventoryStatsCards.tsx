import {
  Box,
  Button,
  Paper,
  Skeleton,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import type { CurationSessionStats } from '../types'

interface InventoryStatsCardsProps {
  stats?: CurationSessionStats
  isPending: boolean
  errorMessage?: string
  onRetry?: () => void
}

type StatCardTone = 'neutral' | 'primary' | 'warning' | 'success' | 'error'

interface StatCardDefinition {
  id: string
  label: string
  value: (stats: CurationSessionStats) => number
  subtitle: (stats: CurationSessionStats) => string
  tone: StatCardTone
}

const CARD_DEFINITIONS: StatCardDefinition[] = [
  {
    id: 'total',
    label: 'Total Sessions',
    value: (stats) => stats.total_sessions,
    subtitle: (stats) => `across ${formatNumber(stats.adapter_count)} ${pluralize(stats.adapter_count, 'adapter')}`,
    tone: 'neutral',
  },
  {
    id: 'new',
    label: 'New / Unreviewed',
    value: (stats) => stats.new_sessions,
    subtitle: () => 'ready for curator review',
    tone: 'primary',
  },
  {
    id: 'in-progress',
    label: 'In Progress',
    value: (stats) => stats.in_progress_sessions,
    subtitle: () => 'being worked on now',
    tone: 'warning',
  },
  {
    id: 'submitted',
    label: 'Submitted',
    value: (stats) => stats.submitted_sessions,
    subtitle: (stats) => `last 7 days: ${formatNumber(stats.submitted_last_7_days)}`,
    tone: 'success',
  },
  {
    id: 'rejected',
    label: 'Rejected',
    value: (stats) => stats.rejected_sessions,
    subtitle: () => 'low quality extractions',
    tone: 'error',
  },
]

function formatNumber(value: number): string {
  return new Intl.NumberFormat('en-US').format(value)
}

function pluralize(value: number, singular: string, plural = `${singular}s`): string {
  return value === 1 ? singular : plural
}

function InventoryStatsCard({
  tone,
  label,
  subtitle,
  value,
}: {
  tone: StatCardTone
  label: string
  subtitle: string
  value: number
}) {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'
  const isNeutral = tone === 'neutral'
  const accentColor = isNeutral ? theme.palette.text.secondary : theme.palette[tone].main
  const labelColor = isNeutral
    ? theme.palette.text.secondary
    : isDark
      ? theme.palette[tone].light
      : theme.palette[tone].dark

  return (
    <Paper
      variant="outlined"
      sx={{
        position: 'relative',
        overflow: 'hidden',
        minHeight: 168,
        p: 2.5,
        borderColor: isNeutral
          ? theme.palette.divider
          : alpha(accentColor, isDark ? 0.34 : 0.28),
        backgroundColor: isNeutral
          ? theme.palette.background.paper
          : alpha(accentColor, isDark ? 0.12 : 0.06),
        backgroundImage: isNeutral
          ? `linear-gradient(135deg, ${alpha(theme.palette.text.primary, isDark ? 0.08 : 0.03)} 0%, ${alpha(theme.palette.text.primary, 0.01)} 100%)`
          : `linear-gradient(135deg, ${alpha(accentColor, isDark ? 0.22 : 0.12)} 0%, ${alpha(accentColor, isDark ? 0.04 : 0.02)} 100%)`,
        boxShadow: isDark
          ? `inset 0 1px 0 ${alpha(theme.palette.common.white, 0.05)}`
          : 'none',
        '&::after': {
          content: '""',
          position: 'absolute',
          right: -24,
          bottom: -28,
          width: 104,
          height: 104,
          borderRadius: '50%',
          backgroundColor: alpha(accentColor, isDark ? 0.14 : 0.08),
          filter: 'blur(6px)',
        },
      }}
    >
      <Stack spacing={1.2} sx={{ position: 'relative', zIndex: 1 }}>
        <Box
          sx={{
            width: 36,
            height: 4,
            borderRadius: 999,
            backgroundColor: isNeutral ? theme.palette.text.secondary : accentColor,
          }}
        />
        <Typography
          variant="overline"
          sx={{
            color: labelColor,
            fontSize: '0.72rem',
            fontWeight: 700,
            letterSpacing: '0.08em',
            lineHeight: 1.2,
          }}
        >
          {label}
        </Typography>
        <Typography
          variant="h3"
          sx={{
            color: theme.palette.text.primary,
            fontSize: { xs: '2rem', md: '2.25rem' },
            fontWeight: 700,
            lineHeight: 1,
          }}
        >
          {formatNumber(value)}
        </Typography>
        <Typography variant="body2" sx={{
          color: "text.secondary"
        }}>
          {subtitle}
        </Typography>
      </Stack>
    </Paper>
  );
}

function LoadingSkeletonCards() {
  return (
    <Box
      sx={{
        display: 'grid',
        gap: 2,
        gridTemplateColumns: {
          xs: '1fr',
          sm: 'repeat(2, minmax(0, 1fr))',
          lg: 'repeat(5, minmax(0, 1fr))',
        },
      }}
    >
      {CARD_DEFINITIONS.map((card) => (
        <Paper
          key={card.id}
          data-testid="inventory-stats-card-skeleton"
          variant="outlined"
          sx={{
            minHeight: 168,
            p: 2.5,
          }}
        >
          <Stack spacing={1.2}>
            <Skeleton variant="rounded" width={36} height={4} />
            <Skeleton variant="text" width="42%" height={20} />
            <Skeleton variant="text" width="58%" height={52} />
            <Skeleton variant="text" width="76%" height={18} />
          </Stack>
        </Paper>
      ))}
    </Box>
  )
}

export default function InventoryStatsCards({
  stats,
  isPending,
  errorMessage,
  onRetry,
}: InventoryStatsCardsProps) {
  if (isPending) {
    return <LoadingSkeletonCards />
  }

  if (errorMessage || !stats) {
    return (
      <Paper
        variant="outlined"
        sx={{
          p: 2.5,
        }}
      >
        <Stack
          direction={{ xs: 'column', sm: 'row' }}
          spacing={2}
          sx={{
            alignItems: { xs: 'flex-start', sm: 'center' },
            justifyContent: "space-between"
          }}>
          <Stack spacing={0.5}>
            <Typography variant="h6">Inventory stats unavailable</Typography>
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              {errorMessage
                ? 'Status counts are temporarily unavailable. Session filters still work normally.'
                : 'Inventory counts will appear here once the stats service responds.'}
            </Typography>
          </Stack>
          {onRetry && (
            <Button onClick={onRetry} size="small" variant="outlined">
              Try again
            </Button>
          )}
        </Stack>
      </Paper>
    );
  }

  return (
    <Box
      sx={{
        display: 'grid',
        gap: 2,
        gridTemplateColumns: {
          xs: '1fr',
          sm: 'repeat(2, minmax(0, 1fr))',
          lg: 'repeat(5, minmax(0, 1fr))',
        },
      }}
    >
      {CARD_DEFINITIONS.map((card) => (
        <InventoryStatsCard
          key={card.id}
          tone={card.tone}
          label={card.label}
          subtitle={card.subtitle(stats)}
          value={card.value(stats)}
        />
      ))}
    </Box>
  )
}
