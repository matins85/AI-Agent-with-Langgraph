import { useEffect, useLayoutEffect, useRef } from 'react'
import { MessageBubble } from './MessageBubble'
import { useChatStore } from '@/stores/chatStore'

export function MessageList() {
  const { messages, streamingMessage } = useChatStore()
  const endRef = useRef<HTMLDivElement>(null)
  const containerRef = useRef<HTMLDivElement>(null)

  // Only auto-scroll when the user is already near the bottom; and use
  // `auto` (jump) instead of `smooth` so streaming doesn't fight the
  // scroll animation. `smooth` queues an animation per token — for a
  // 300-token answer that's ~300 overlapping animations, which the
  // browser ends up dropping anyway and feels laggy.
  useLayoutEffect(() => {
    const el = containerRef.current
    if (!el) return
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight
    if (distanceFromBottom < 160) {
      endRef.current?.scrollIntoView({ behavior: 'auto', block: 'end' })
    }
  }, [messages.length, streamingMessage?.content, streamingMessage?.steps.length, streamingMessage?.pendingApprovals.length])

  // Jump once when a new conversation loads, regardless of position.
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'auto', block: 'end' })
  }, [messages.length === 0])

  const empty = messages.length === 0 && !streamingMessage

  return (
    <div ref={containerRef} style={{ flex: 1, overflowY: 'auto', padding: '0 20px' }}>
      <div style={{ maxWidth: 760, margin: '0 auto', padding: '32px 0 40px' }}>
        {empty && (
          <div style={{
            textAlign: 'center',
            padding: '80px 20px 20px',
          }}>
            <h1 style={{ marginBottom: 10 }}>What are we looking at today?</h1>
            <p style={{
              color: 'var(--text-secondary)',
              fontSize: 15,
              margin: 0,
            }}>
              Ask about your data, request an analysis, or make a change.<br />
              I'll show my reasoning as I work.
            </p>
          </div>
        )}

        {messages.map((m, i) => (
          <div
            key={m.id}
            style={{
              borderTop: i === 0 ? 'none' : '1px solid var(--border-hair)',
              paddingTop: i === 0 ? 0 : 8,
            }}
          >
            <MessageBubble message={m} />
          </div>
        ))}

        {streamingMessage && (
          <div style={{
            borderTop: messages.length > 0 ? '1px solid var(--border-hair)' : 'none',
            paddingTop: messages.length > 0 ? 8 : 0,
          }}>
            <MessageBubble
              message={{
                id: streamingMessage.id,
                conversation: '',
                role: 'assistant',
                content: streamingMessage.content,
                created_at: new Date().toISOString(),
              }}
              streaming
              streamingSteps={streamingMessage.steps}
              streamingAttachments={streamingMessage.attachments}
              streamingSources={streamingMessage.sources}
              streamingModelsUsed={streamingMessage.modelsUsed}
              streamingApprovals={streamingMessage.pendingApprovals}
            />
          </div>
        )}

        <div ref={endRef} />
      </div>
    </div>
  )
}
