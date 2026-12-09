/**
 * A single message in the chat.
 *
 * Border-box aesthetic:
 *   - User messages: subtle muted fill, right-aligned
 *   - Assistant messages: hairline-bordered container, left-aligned
 *   - Thinking panel sits above the response text inside the same container
 *   - Analytics attachments appear below the text, still inside the border
 */
import { memo, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Tag, Button, Tooltip } from 'antd'
import {
  LikeOutlined, DislikeOutlined, CopyOutlined, CheckOutlined,
} from '@ant-design/icons'
import { ThinkingPanel } from './ThinkingPanel'
import { AnalyticsRenderer } from '@/components/analytics/AnalyticsRenderer'
import { ApprovalCard, type ApprovalEvent } from '@/components/approval/ApprovalCard'
import { CodeBlock } from './CodeBlock'
import { SourcesPanel } from './SourcesPanel'
import { ClarificationOptions } from './ClarificationOptions'
import type { Message, ModelUsed, Source } from '@/types'

const MARKDOWN_COMPONENTS = {
  code: CodeBlock as any,
}

interface Props {
  message: Message
  streaming?: boolean
  streamingSteps?: Message['steps']
  streamingAttachments?: any[]
  streamingSources?: Source[]
  streamingModelsUsed?: ModelUsed[]
  streamingApprovals?: ApprovalEvent[]
}

function MessageBubbleImpl({
  message, streaming, streamingSteps, streamingAttachments, streamingSources, streamingModelsUsed, streamingApprovals,
}: Props) {
  const isUser = message.role === 'user'
  const steps = streaming ? streamingSteps : message.steps
  const attachments = streaming ? streamingAttachments : message.attachments
  const sources = streaming ? (streamingSources ?? []) : (message.sources ?? [])
  const modelsUsed = streaming ? (streamingModelsUsed ?? []) : (message.models_used ?? [])
  const approvals = streaming ? (streamingApprovals ?? []) : ((message.approvals ?? []) as ApprovalEvent[])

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
          We render full Markdown LIVE while streaming — headings, bold,
          tables, lists and code all format as the tokens arrive, instead
          of popping in only at the end. Incomplete syntax (a half-typed
          **bold or an open ```fence) renders as literal characters until
          it closes, exactly like ChatGPT/Claude. Performance is fine
          because: (a) the backend batches tokens (~40 frames/sec), and
          (b) the store coalesces updates with requestAnimationFrame, so
          Markdown re-parses at most ~60x/sec on a few KB — well under a
          frame's budget. The blinking cursor sits just after the text
          while streaming. */}
      {(message.content || streaming) && (
        <div
          className={`md-body${streaming && message.content ? ' is-streaming' : ''}`}
          style={{ marginBottom: attachments?.length ? 14 : 0 }}
        >
          <ReactMarkdown remarkPlugins={[remarkGfm]} components={MARKDOWN_COMPONENTS}>
            {message.content || ' '}
          </ReactMarkdown>
        </div>
      )}

      {/* Pre-token skeleton — the agent has started work (steps are running)
          but hasn't emitted any tokens yet. Shows the user something is
          about to happen instead of an empty gap. */}
      {streaming && !message.content && steps && steps.length > 0 && (
        <div className="response-skeleton" aria-hidden>
          <div className="skeleton-line" style={{ width: '92%' }} />
          <div className="skeleton-line" style={{ width: '78%' }} />
          <div className="skeleton-line" style={{ width: '64%' }} />
        </div>
      )}

      {/* Clarification — the agent asks what a word means, with real
          values from the data as one-click answers. */}
      {attachments?.filter((a: any) => a?.type === 'clarification' && !a.resolved)
        .map((a: any, i: number) => (
          <ClarificationOptions key={`clar-${i}`} messageId={message.id}
                                options={a.options ?? []} streaming={!!streaming} />
        ))}

      {/* Analytics (tables, charts) */}
      {attachments && attachments.filter((a: any) => a?.type !== 'clarification').length > 0 && (
        <AnalyticsRenderer attachments={attachments.filter((a: any) => a?.type !== 'clarification')} />
      )}

      {/* Sources — citations the agent used to ground this reply.
          Appears whether streaming or settled; the component hides
          itself when the list is empty, so it's safe for chitchat too. */}
      {sources.length > 0 && <SourcesPanel sources={sources} />}

      {/* Models used — small footer showing which LLMs ran. */}
      {modelsUsed.length > 0 && (
        <div className="models-used">
          <span className="models-used-label">Answered by:</span>
          {modelsUsed.map((m) => (
            <Tooltip key={m.role} title={`${m.role} · ${m.provider}`}>
              <span className="models-used-chip">{m.model_id}</span>
            </Tooltip>
          ))}
        </div>
      )}

      {/* Feedback row — copy + thumbs */}
      {!streaming && message.content && (
        <div className="message-actions" style={{ display: 'flex', gap: 2, marginTop: 10 }}>
          <CopyMessageButton text={message.content} />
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

function CopyMessageButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  const onCopy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      setTimeout(() => setCopied(false), 1400)
    } catch {
      // Clipboard API can be blocked; fail silently.
    }
  }
  return (
    <Tooltip title={copied ? 'Copied' : 'Copy'}>
      <Button
        type="text"
        size="small"
        icon={copied ? <CheckOutlined /> : <CopyOutlined />}
        onClick={onCopy}
        aria-label="Copy message"
      />
    </Tooltip>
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
  if ((prev.streamingSources?.length ?? 0) !== (next.streamingSources?.length ?? 0)) return false
  if ((prev.streamingModelsUsed?.length ?? 0) !== (next.streamingModelsUsed?.length ?? 0)) return false
  if ((prev.streamingApprovals?.length ?? 0) !== (next.streamingApprovals?.length ?? 0)) return false
  const apKey = (m: any) => (m.approvals ?? []).map((a: any) => a.status).join('|')
  if (apKey(prev.message) !== apKey(next.message)) return false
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
