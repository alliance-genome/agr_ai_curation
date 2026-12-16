import ContentCopyIcon from '@mui/icons-material/ContentCopy'
import { Box, ButtonBase, IconButton, Tooltip } from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import type { MouseEvent, ReactNode } from 'react'

import type { EvidenceNavigationCommand, EvidenceNavigationFragment } from './types'
import {
  buildEvidenceLocationLabel,
  dispatchEvidenceNavigationCommand,
} from './navigationPresentation'

interface EvidenceNavigationQuoteCardProps {
  command: EvidenceNavigationCommand | null
  quote: string
  quoteContent?: ReactNode
  ariaLabel: string
  appearance: 'chat' | 'workspace'
  accentColor?: string
  debugContext?: Record<string, unknown>
  footerText?: string | null
  copyButtonAriaLabel?: string | null
  onCopy?: ((event: MouseEvent<HTMLButtonElement>) => void) | null
}

function buildPassageChipLabel(fragment: EvidenceNavigationFragment, index: number): string {
  return fragment.pageNumber != null
    ? `${index + 1} · p.${fragment.pageNumber}`
    : `${index + 1}`
}

function buildPassageChipAriaLabel(
  fragment: EvidenceNavigationFragment,
  index: number,
  total: number,
): string {
  const locationParts: string[] = []
  if (fragment.pageNumber != null) {
    locationParts.push(`page ${fragment.pageNumber}`)
  }
  if (fragment.sectionTitle) {
    locationParts.push(fragment.sectionTitle)
  }
  const locationSuffix = locationParts.length > 0 ? ` (${locationParts.join(', ')})` : ''
  return `Show passage ${index + 1} of ${total}${locationSuffix} in the paper`
}

function buildCardLocationLabel(command: EvidenceNavigationCommand | null): string | null {
  if (!command) {
    return 'This passage cannot be shown in the paper'
  }
  const fragments = command.sourceFragments
  if (fragments && fragments.length > 1) {
    const distinctPages = Array.from(
      new Set(
        fragments
          .map((fragment) => fragment.pageNumber)
          .filter((page): page is number => page != null),
      ),
    ).sort((left, right) => left - right)
    if (distinctPages.length > 1) {
      return `pp. ${distinctPages.join(', ')} · ${fragments.length} passages`
    }
  }
  return buildEvidenceLocationLabel({
    pageNumber: command.pageNumber ?? command.anchor.page_number ?? null,
    sectionTitle: command.sectionTitle ?? command.anchor.section_title ?? null,
    subsectionTitle: command.anchor.subsection_title ?? null,
  })
}

export default function EvidenceNavigationQuoteCard({
  command,
  quote,
  quoteContent,
  ariaLabel,
  appearance,
  accentColor,
  debugContext,
  footerText = 'Click to show this passage in the paper',
  copyButtonAriaLabel = null,
  onCopy = null,
}: EvidenceNavigationQuoteCardProps) {
  const theme = useTheme()
  const locationLabel = buildCardLocationLabel(command)
  const sourceFragments = command?.sourceFragments && command.sourceFragments.length > 1
    ? command.sourceFragments
    : null
  const isChatAppearance = appearance === 'chat'
  const chatSurfaceColor = theme.palette.secondary.main
  const chatSurfaceTextColor = theme.palette.getContrastText(chatSurfaceColor)
  const chatAccentColor = accentColor ?? alpha(theme.palette.info.main, 0.72)
  const workspaceAccentColor = accentColor ?? theme.palette.success.main
  const visibleAccentColor = isChatAppearance ? chatAccentColor : workspaceAccentColor
  const hasCopyButton = Boolean(onCopy && copyButtonAriaLabel)
  const hasActionRow = Boolean(sourceFragments || hasCopyButton)

  return (
    <Box sx={{
      backgroundColor: isChatAppearance
        ? theme.palette.mode === 'dark'
          ? alpha(chatSurfaceTextColor, 0.08)
          : alpha(theme.palette.background.paper, 0.72)
        : alpha(theme.palette.primary.main, 0.08),
      borderRadius: '8px',
      border: isChatAppearance ? 0 : `1px solid ${alpha(theme.palette.primary.main, 0.42)}`,
      borderLeft: `3px solid ${visibleAccentColor}`,
      overflowWrap: 'anywhere',
      '@media (hover: hover) and (pointer: fine)': {
        '& .evidence-quote-copy': { visibility: 'hidden' },
        '&:hover .evidence-quote-copy, &:focus-within .evidence-quote-copy': {
          visibility: 'visible',
        },
      },
    }}>
      <Box
        aria-label={ariaLabel}
        component="button"
        disabled={!command}
        onClick={command
          ? () => dispatchEvidenceNavigationCommand(command, debugContext)
          : undefined}
        sx={{
          backgroundColor: 'transparent',
          borderRadius: '8px',
          border: 0,
          px: '12px',
          py: '10px',
          cursor: command ? 'pointer' : 'not-allowed',
          display: 'block',
          font: 'inherit',
          textAlign: 'left',
          width: '100%',
          transition: 'background-color 140ms ease',
          color: theme.palette.text.primary,
          '&:hover:not(:disabled)': {
            backgroundColor: isChatAppearance
              ? theme.palette.mode === 'dark'
                ? alpha(chatSurfaceTextColor, 0.12)
                : alpha(theme.palette.background.paper, 0.9)
              : alpha(theme.palette.primary.main, 0.12),
          },
          '&:focus-visible': {
            outline: `2px solid ${visibleAccentColor}`,
            outlineOffset: '2px',
          },
          '&:disabled': {
            opacity: 0.72,
          },
        }}
        type="button"
      >
        {locationLabel ? <Box
          sx={{
            fontSize: '11px',
            color: 'text.secondary',
            mb: '4px',
            fontWeight: isChatAppearance ? 400 : 700,
          }}
        >
          {locationLabel}
        </Box> : null}

        <Box
          sx={{
            fontSize: isChatAppearance ? '13px' : '0.82rem',
            fontStyle: 'italic',
            lineHeight: 1.5,
            color: 'text.primary',
            fontWeight: isChatAppearance ? 400 : 500,
          }}
        >
          &ldquo;{quoteContent ?? quote}&rdquo;
        </Box>

        {footerText ? (
          <Box
            sx={{
              fontSize: '11px',
              color: 'text.secondary',
              mt: '6px',
            }}
          >
            {footerText}
          </Box>
        ) : null}
      </Box>

      {hasActionRow ? (
        <Box
          role="group"
          aria-label="Evidence quote actions"
          tabIndex={0}
          sx={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: sourceFragments ? 'space-between' : 'flex-end',
            flexWrap: 'wrap',
            gap: '6px',
            px: '8px',
            pb: '8px',
            '&:focus-visible': { outline: `2px solid ${theme.palette.primary.main}`, outlineOffset: 2 },
          }}
        >
          {sourceFragments && command ? (
            <Box
              data-testid="evidence-quote-passage-chips"
              sx={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                gap: '4px',
                pl: '4px',
              }}
            >
              {sourceFragments.map((fragment, index) => (
                <ButtonBase
                  key={`${fragment.spanId ?? fragment.chunkId ?? 'fragment'}-${index}`}
                  type="button"
                  aria-label={buildPassageChipAriaLabel(fragment, index, sourceFragments.length)}
                  onClick={() => dispatchEvidenceNavigationCommand(
                    { ...command, activeFragmentIndex: index },
                    {
                      ...debugContext,
                      passageIndex: index + 1,
                      passageCount: sourceFragments.length,
                      fragmentPage: fragment.pageNumber,
                    },
                  )}
                  sx={{
                    px: '6px',
                    py: '2px',
                    borderRadius: '999px',
                    border: `1px solid ${alpha(visibleAccentColor, 0.45)}`,
                    backgroundColor: alpha(visibleAccentColor, theme.palette.mode === 'dark' ? 0.14 : 0.1),
                    color: theme.palette.text.primary,
                    fontSize: '11px',
                    fontWeight: 500,
                    fontVariantNumeric: 'tabular-nums',
                    lineHeight: 1.4,
                    '&:hover': {
                      backgroundColor: alpha(visibleAccentColor, theme.palette.mode === 'dark' ? 0.24 : 0.18),
                    },
                    '&:focus-visible': {
                      outline: `2px solid ${visibleAccentColor}`,
                      outlineOffset: '1px',
                    },
                    '@media (hover: none)': {
                      minWidth: 44,
                      minHeight: 44,
                      px: '10px',
                    },
                  }}
                >
                  {buildPassageChipLabel(fragment, index)}
                </ButtonBase>
              ))}
            </Box>
          ) : null}

          {hasCopyButton && onCopy && copyButtonAriaLabel ? (
            <Tooltip title="Copy evidence quote">
              <IconButton
                className="evidence-quote-copy"
                aria-label={copyButtonAriaLabel}
                onClick={onCopy}
                size="small"
                sx={{
                  backgroundColor: theme.palette.background.paper,
                  color: theme.palette.text.primary,
                  border: `1px solid ${theme.palette.divider}`,
                  borderRadius: '6px',
                  width: 40,
                  height: 40,
                  '&:hover': { backgroundColor: theme.palette.background.paper, color: theme.palette.primary.main },
                  '&:focus-visible': { outline: `2px solid ${theme.palette.primary.main}`, outlineOffset: 2 },
                  '@media (hover: none)': { width: 44, height: 44 },
                }}
                type="button"
              >
                <ContentCopyIcon fontSize="inherit" />
              </IconButton>
            </Tooltip>
          ) : null}
        </Box>
      ) : null}
    </Box>
  )
}
