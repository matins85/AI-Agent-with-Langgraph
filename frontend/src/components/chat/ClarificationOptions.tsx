/**
 * One-click answers to the agent's "what did you mean by …?" question.
 * Each option is a real value found in the data. Clicking sends it as the
 * user's reply; the agent then re-runs the original question with it.
 * Only the latest assistant message shows live buttons.
 */
import { useChatStore } from '@/stores/chatStore'
import { useChatStream } from '@/hooks/useChatStream'

interface Props {
  messageId: string
  options: string[]
  streaming: boolean
}

export function ClarificationOptions({ messageId, options, streaming }: Props) {
  const { sendMessage } = useChatStream()
  const isLatest = useChatStore((s) => {
    const msgs = s.messages
    return streaming || (msgs.length > 0 && msgs[msgs.length - 1].id === messageId)
  })
  const busy = useChatStore((s) => !!s.streamingMessage?.isStreaming)

  if (!options.length || !isLatest) return null

  return (
    <div className="clarify-options" role="group" aria-label="Choose what you meant">
      {options.map((opt) => (
        <button
          key={opt}
          type="button"
          className="clarify-option"
          disabled={busy}
          onClick={() => sendMessage(opt)}
        >
          {opt}
        </button>
      ))}
    </div>
  )
}
