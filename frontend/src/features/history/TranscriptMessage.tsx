import { Box } from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import type { Theme } from '@mui/material/styles'

import type { OutputSetAsideNotice } from '@/features/curation/setAside/setAsideSummary'
import ChatTableOutputs from '@/components/Chat/ChatTableOutputs'
import CurationHandoffCard, { type CurationHandoffInfo } from '@/components/Chat/CurationHandoffCard'
import {
  formatReadingChangedNoticeDisplay,
  isLegacyEmptyFlowSummaryPlaceholder,
} from '@/components/Chat/chatMessageUtils'
import EvidenceCard from '@/components/Chat/EvidenceCard'
import FileDownloadCard, { type FileInfo } from '@/components/Chat/FileDownloadCard'
import FlowStepEvidenceCard from '@/components/Chat/FlowStepEvidenceCard'
import type { EvidenceRecord } from '@/features/curation/types'
import type { ReadingChangedNotice } from '@/services/chatHistoryApi'
import type { FlowStepEvidenceDetails } from '@/types/AuditEvent'

export type TranscriptMessageRole = 'user' | 'assistant' | 'flow'
type TranscriptFileFormat = 'csv' | 'tsv' | 'json'

export interface TranscriptMessageRecord {
  id?: string
  role: TranscriptMessageRole
  content: string
  timestamp?: string | Date | null
  type?: 'text' | 'file_download' | 'reading_changed'
  readingNotice?: ReadingChangedNotice
  setAsideNotices?: OutputSetAsideNotice[]
  fileData?: FileInfo | null
  flowStepEvidence?: FlowStepEvidenceDetails | null
  evidenceRecords?: EvidenceRecord[] | null
  curationHandoff?: CurationHandoffInfo | null
}

interface TranscriptMessageProps {
  message: TranscriptMessageRecord
}

function assertUnreachable(value: never, context: string): never {
  throw new Error(`Unhandled ${context}: ${String(value)}`)
}

function parseTranscriptFileFormat(format: string): TranscriptFileFormat {
  switch (format.toLowerCase()) {
    case 'csv':
      return 'csv'
    case 'tsv':
      return 'tsv'
    case 'json':
      return 'json'
    default:
      throw new Error(`Unsupported transcript file format: ${format}`)
  }
}

function getRoleLabel(role: TranscriptMessageRole): string {
  switch (role) {
    case 'assistant':
      return 'AI Assistant'
    case 'flow':
      return 'Flow'
    case 'user':
      return 'You'
  }

  return assertUnreachable(role, 'transcript message role')
}

function getBubbleStyles(
  role: TranscriptMessageRole,
  hasEvidenceCard: boolean,
  theme: Theme,
): {
  alignSelf: 'flex-start' | 'flex-end'
  maxWidth: string
  backgroundColor: string
  color: string
  borderRadius: string
  boxShadow: string
} {
  const messageShadow = `0 1px 3px ${alpha(theme.palette.common.black, theme.palette.mode === 'dark' ? 0.28 : 0.12)}`

  switch (role) {
    case 'user':
      return {
        alignSelf: 'flex-end',
        maxWidth: '78%',
        backgroundColor: theme.palette.mode === 'dark' ? theme.palette.grey[800] : theme.palette.grey[100],
        color: theme.palette.text.primary,
        borderRadius: '12px 12px 4px 12px',
        boxShadow: messageShadow,
      }
    case 'flow':
      return {
        alignSelf: 'flex-start',
        maxWidth: '85%',
        backgroundColor: theme.palette.mode === 'dark'
          ? alpha(theme.palette.common.white, 0.08)
          : alpha(theme.palette.text.primary, 0.06),
        color: theme.palette.text.primary,
        borderRadius: '12px 12px 12px 4px',
        boxShadow: messageShadow,
      }
    case 'assistant':
      return {
        alignSelf: 'flex-start',
        maxWidth: '85%',
        backgroundColor: theme.palette.secondary.main,
        color: theme.palette.secondary.contrastText,
        borderRadius: hasEvidenceCard ? '12px 12px 4px 4px' : '12px 12px 12px 4px',
        boxShadow: messageShadow,
      }
  }

  return assertUnreachable(role, 'transcript message role')
}

export default function TranscriptMessage({ message }: TranscriptMessageProps) {
  const theme = useTheme()

  if (message.type === 'reading_changed') {
    const noticeDisplay = formatReadingChangedNoticeDisplay(message)
    return (
      <Box
        data-testid="transcript-reading-changed-divider"
        role="status"
        title={noticeDisplay.tooltip}
        sx={{
          display: 'flex',
          alignItems: 'center',
          gap: 1,
          width: '100%',
          color: 'text.secondary',
          fontSize: '12px',
          lineHeight: 1.3,
        }}
      >
        <Box sx={{ flex: 1, height: '1px', bgcolor: 'divider' }} aria-hidden="true" />
        <Box
          component="span"
          sx={{
            whiteSpace: 'nowrap',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            maxWidth: '75%',
          }}
        >
          {noticeDisplay.label}
        </Box>
        <Box sx={{ flex: 1, height: '1px', bgcolor: 'divider' }} aria-hidden="true" />
      </Box>
    )
  }

  if (message.role === 'flow' && message.flowStepEvidence) {
    return (
      <FlowStepEvidenceCard
        containerTestId="transcript-flow-step-evidence-card"
        details={message.flowStepEvidence}
        emptyStateTestId="transcript-flow-step-evidence-empty"
        interactionMode="readOnly"
      />
    )
  }

  const hasEvidenceCard = (message.evidenceRecords?.length ?? 0) > 0
  const bubbleStyles = getBubbleStyles(message.role, hasEvidenceCard, theme)
  const transcriptFile =
    message.type === 'file_download' && message.fileData
      ? (() => {
          parseTranscriptFileFormat(message.fileData.format)
          return message.fileData
        })()
      : null

  return (
    <Box
      data-testid={`transcript-message-${message.role}`}
      sx={{
        alignSelf: bubbleStyles.alignSelf,
        maxWidth: bubbleStyles.maxWidth,
        display: 'flex',
        flexDirection: 'column',
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          backgroundColor: bubbleStyles.backgroundColor,
          color: bubbleStyles.color,
          padding: '8px 12px',
          borderRadius: bubbleStyles.borderRadius,
          boxShadow: bubbleStyles.boxShadow,
        }}
      >
        <Box
          sx={{
            fontSize: '10.5px',
            fontWeight: 600,
            opacity: 0.75,
            mb: '3px',
            textTransform: 'uppercase',
            letterSpacing: '0.06em',
          }}
        >
          {getRoleLabel(message.role)}
        </Box>

        <Box
          sx={{
            fontSize: '13.5px',
            lineHeight: 1.45,
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {transcriptFile ? (
            <FileDownloadCard
              allowDownload={false}
              cardTestId="transcript-file-card"
              file={transcriptFile}
            />
          ) : message.setAsideNotices?.length ? (
            <ChatTableOutputs content={message.content} notices={message.setAsideNotices} />
          ) : message.content.trim() && !(message.curationHandoff && isLegacyEmptyFlowSummaryPlaceholder(message.content)) ? (
            message.content
          ) : null}
          {message.curationHandoff ? (
            <CurationHandoffCard
              cardTestId="transcript-curation-handoff-card"
              handoff={message.curationHandoff}
            />
          ) : null}
        </Box>
      </Box>

      {message.role === 'assistant' && hasEvidenceCard ? (
        <EvidenceCard
          containerTestId="transcript-evidence-card"
          headerIconTestId="transcript-evidence-card-header-icon"
          evidenceRecords={message.evidenceRecords ?? []}
          interactionMode="readOnly"
          quoteTestId="transcript-evidence-quote"
        />
      ) : null}
    </Box>
  )
}
