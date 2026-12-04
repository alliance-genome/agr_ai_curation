import type { KeyboardEvent, ChangeEvent, RefObject } from 'react'

interface ChatComposerProps {
  textareaRef: RefObject<HTMLTextAreaElement>
  inputMessage: string
  isLoading: boolean
  isReadingSelectionEmpty?: boolean
  readingFilesError?: string | null
  onInputChange: (event: ChangeEvent<HTMLTextAreaElement>) => void
  onKeyPress: (event: KeyboardEvent<HTMLTextAreaElement>) => void
  onSendMessage: () => void
}

function ChatComposer({
  textareaRef,
  inputMessage,
  isLoading,
  isReadingSelectionEmpty = false,
  readingFilesError = null,
  onInputChange,
  onKeyPress,
  onSendMessage,
}: ChatComposerProps) {
  const isReadingBlocked = isReadingSelectionEmpty || Boolean(readingFilesError)
  return (
    <div className="chat-composer-wrapper">
      {isReadingSelectionEmpty ? (
        <div className="chat-reading-warning" role="alert">
          Select at least one file in Reading to continue.
        </div>
      ) : readingFilesError ? (
        <div className="chat-reading-warning" role="alert">
          Unable to load files for Reading. Retry in the chat header to continue.
        </div>
      ) : null}
      <div className="input-container">
        <textarea
          ref={textareaRef}
          className="message-input"
          placeholder="Type your message..."
          value={inputMessage}
          onChange={onInputChange}
          onKeyPress={onKeyPress}
          rows={1}
        />
        <button
          className="send-button"
          aria-label="Send message"
          onClick={onSendMessage}
          disabled={isLoading || isReadingBlocked || !inputMessage.trim()}
        >
          <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
            <path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/>
          </svg>
        </button>
      </div>
    </div>
  )
}

export default ChatComposer
