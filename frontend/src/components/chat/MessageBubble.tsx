/**
 * A single message in the chat.
 *
 * Border-box aesthetic:
 *   - User messages: subtle muted fill, right-aligned
 *   - Assistant messages: hairline-bordered container, left-aligned
 *   - Thinking panel sits above the response text inside the same container
 *   - Analytics attachments appear below the text, still inside the border
 */
import { memo } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Tag, Button, Tooltip } from 'antd'
import { LikeOutlined, DislikeOutlined } from '@ant-design/icons'
import { ThinkingPanel } from './ThinkingPanel'
import { AnalyticsRenderer } from '@/components/analytics/AnalyticsRenderer'
import { ApprovalCard, type ApprovalEvent } from '@/components/approval/ApprovalCard'
import type { Message } from '@/types'

interface Props {
  message: Message
  streaming?: boolean
  streamingSteps?: Message['steps']
  streamingAttachments?: any[]
  streamingApprovals?: ApprovalEvent[]
}

function MessageBubbleImpl({
  message, streaming, streamingSteps, streamingAttachments, streamingApprovals,
}: Props) {
  const isUser = message.role === 'user'
  const steps = streaming ? streamingSteps : message.steps
  const attachments = streaming ? streamingAttachments : message.attachments
  const approvals = streaming ? (streamingApprovals ?? []) : []

  if (isUser) {
    return (
      <div style={{ display: 'flex', justifyContent: 'flex-end', padding: '8px 0' }}>
        <div style={{
          maxWidth: '78%',
          background: 'var(--bg-sunken)',
          border: '1px solid var(--border-hair)',
          borderRadius: 'var(--radius)',
          padding: '10px 14px',
          fontSize: 15,
          lineHeight: 1.5,
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-word',
        }}>
          {message.content}
        </div>
      </div>
    )
  }

  // Assistant
  return (
    <div style={{ padding: '14px 0' }}>
      {/* Byline — serif, small, "the agent speaking" */}
      <div style={{
        display: 'flex',
        alignItems: 'baseline',
        gap: 10,
        marginBottom: 10,
      }}>
        <span style={{
          fontFamily: 'var(--font-serif)',
          fontSize: 14,
          fontWeight: 500,
          color: 'var(--text-primary)',
        }}>
          Agent
        </span>
        {!streaming && message.scores?.overall !== undefined && (
          <ConfidenceChip score={message.scores.overall} />
        )}
      </div>

      {/* Thinking panel */}
      {steps && steps.length > 0 && (
        <div style={{ marginBottom: 12 }}>
          <ThinkingPanel steps={steps} isStreaming={streaming ?? false} />
        </div>
      )}

      {/* Approval cards */}
      {approvals.map((approval) => (
        <div key={approval.approval_id} style={{ marginBottom: 12 }}>
          <ApprovalCard approval={approval} />
        </div>
      ))}

      {/* Response text.
          While streaming we render as plain text with preserved whitespace —
          running ReactMarkdown on an ever-growing string costs O(N²) and is
          the single worst offender for perceived stream speed. The moment
          the stream ends and `streaming` flips to false, we switch to the
          full markdown renderer with code blocks, tables, etc. */}
      {(message.content || streaming) && (
        streaming ? (
          <div
            className="md-body streaming-body"
            style={{
              marginBottom: attachments?.length ? 14 : 0,
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
              fontSize: 15,
              lineHeight: 1.6,
            }}
          >
            {message.content}
            <span className="streaming-cursor" aria-hidden>▋</span>
          </div>
        ) : (
          <div className="md-body" style={{ marginBottom: attachments?.length ? 14 : 0 }}>
            <ReactMarkdown remarkPlugins={[remarkGfm]}>
              {message.content || ' '}
            </ReactMarkdown>
          </div>
        )
      )}

      {/* Analytics (tables, charts) */}
      {attachments && attachments.length > 0 && (
        <AnalyticsRenderer attachments={attachments} />
      )}

      {/* Feedback row */}
      {!streaming && message.content && (
        <div style={{ display: 'flex', gap: 2, marginTop: 10 }}>
          <Tooltip title="Good answer">
            <Button type="text" size="small" icon={<LikeOutlined />} />
          </Tooltip>
          <Tooltip title="Could be better">
            <Button type="text" size="small" icon={<DislikeOutlined />} />
          </Tooltip>
        </div>
      )}
    </div>
  )
}

/**
 * Only re-render when something that actually changed is visible on screen.
 * For settled messages (streaming === false) React.memo's shallow compare
 * on `message` saves us from re-rendering the whole history on every token.
 * For the streaming message, we re-render only when content or step count
 * or approvals change — not on identity-only state churn.
 */
export const MessageBubble = memo(MessageBubbleImpl, (prev, next) => {
  if (prev.message.id !== next.message.id) return false
  if (prev.message.content !== next.message.content) return false
  if (prev.streaming !== next.streaming) return false
  if ((prev.streamingSteps?.length ?? 0) !== (next.streamingSteps?.length ?? 0)) return false
  if ((prev.streamingAttachments?.length ?? 0) !== (next.streamingAttachments?.length ?? 0)) return false
  if ((prev.streamingApprovals?.length ?? 0) !== (next.streamingApprovals?.length ?? 0)) return false
  // Catch step-status transitions (running → complete) without a length change.
  const prevStepKey = prev.streamingSteps?.map(s => s.status).join('|') ?? ''
  const nextStepKey = next.streamingSteps?.map(s => s.status).join('|') ?? ''
  if (prevStepKey !== nextStepKey) return false
  return true
})

function ConfidenceChip({ score }: { score: number }) {
  const pct = Math.round(score * 100)
  if (score >= 0.85) {
    return <Tag style={{ borderColor: 'var(--success)', color: 'var(--accent-text)', background: 'var(--success-muted)', borderRadius: 4, fontSize: 11, margin: 0 }}>Confidence {pct}%</Tag>
  }
  if (score >= 0.65) {
    return <Tag style={{ borderColor: 'var(--warning)', color: '#7A5520', background: 'var(--warning-muted)', borderRadius: 4, fontSize: 11, margin: 0 }}>Moderate {pct}%</Tag>
  }
  return <Tag style={{ borderColor: 'var(--danger)', color: 'var(--danger)', background: 'var(--danger-muted)', borderRadius: 4, fontSize: 11, margin: 0 }}>Low {pct}%</Tag>
}
