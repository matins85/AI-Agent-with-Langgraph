/**
 * The agent's thinking display.
 *
 * Three states:
 *   1. Streaming  — one compact line with a subtle pulse + the current step summary
 *                    ("Thinking · Fetching data"). No timeline chrome.
 *   2. Completed  — collapsed summary: "Thought for 2.1s" with a chevron.
 *   3. Expanded   — the vertical timeline with dot + label + per-step duration.
 *
 * This matches the reading pattern: you only want detail when you ask for it.
 */
import { useState } from 'react'
import {
  CaretDownOutlined,
  CaretRightOutlined,
  CheckOutlined,
  CloseOutlined,
} from '@ant-design/icons'
import type { AgentStep } from '@/types'

interface Props {
  steps: AgentStep[]
  isStreaming: boolean
}

const NODE_LABEL: Record<string, string> = {
  context_loader: 'Loading context',
  input_guardrails: 'Checking input',
  query_reformulation: 'Understanding',
  model_selector: 'Selecting model',
  router: 'Routing',
  rag_selector: 'Choosing strategy',
  retrieve: 'Fetching data',
  analytics_execute: 'Building analysis',
  analytics_planner: 'Planning analytics',
  mutation_planner: 'Planning change',
  human_approval: 'Awaiting approval',
  execute_mutation: 'Executing',
  response_generator: 'Writing answer',
  response_validator: 'Validating',
  output_guardrails: 'Output check',
  memory_update: 'Saving',
  tool_call: 'Tool',
}

function labelFor(step: AgentStep) {
  return NODE_LABEL[step.node_name] ?? step.node_name
}

function stepDuration(step: AgentStep): number | null {
  if (step.duration_ms != null) return step.duration_ms
  if (step.started_at && step.completed_at) {
    const d = new Date(step.completed_at).getTime() - new Date(step.started_at).getTime()
    return d > 0 ? d : null
  }
  return null
}

function totalMs(steps: AgentStep[]): number {
  return steps.reduce((sum, s) => sum + (stepDuration(s) ?? 0), 0)
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms}ms`
  const s = ms / 1000
  if (s < 10) return `${s.toFixed(1)}s`
  return `${Math.round(s)}s`
}

export function ThinkingPanel({ steps, isStreaming }: Props) {
  const [expanded, setExpanded] = useState(false)

  if (steps.length === 0 && !isStreaming) return null

  // ------------------------------------------------------------------
  // 1. Streaming — a single quiet line
  // ------------------------------------------------------------------
  if (isStreaming) {
    const currentStep = [...steps].reverse().find((s) => s.status === 'running')
                    ?? steps[steps.length - 1]
    const label = currentStep ? labelFor(currentStep) : 'Thinking'

    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          padding: '4px 0',
          fontSize: 13,
          color: 'var(--text-secondary)',
        }}
      >
        <ThinkingSpinner />
        <span className="shimmer" style={{ fontStyle: 'italic' }}>
          {label}
        </span>
        {steps.length > 1 && (
          <span style={{ color: 'var(--text-tertiary)', fontSize: 12 }}>
            · {steps.filter((s) => s.status === 'complete').length} of {steps.length}
          </span>
        )}
        <style>{`
          @keyframes shimmer {
            0%, 100% { opacity: 0.55; }
            50% { opacity: 1; }
          }
          .shimmer { animation: shimmer 1.6s ease-in-out infinite; }
          @media (prefers-reduced-motion: reduce) {
            .shimmer { animation: none; opacity: 0.85; }
          }
        `}</style>
      </div>
    )
  }

  // ------------------------------------------------------------------
  // 2. Completed — collapsed "Thought for Xs"
  // ------------------------------------------------------------------
  const duration = totalMs(steps)
  const hasFailure = steps.some((s) => s.status === 'failed')

  if (!expanded) {
    return (
      <button
        onClick={() => setExpanded(true)}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 6,
          padding: '2px 8px 2px 4px',
          background: 'transparent',
          border: 'none',
          borderRadius: 4,
          cursor: 'pointer',
          color: hasFailure ? 'var(--danger)' : 'var(--text-tertiary)',
          fontSize: 13,
          fontStyle: 'italic',
          transition: 'color 0.15s ease',
        }}
        onMouseEnter={(e) => (e.currentTarget.style.color = hasFailure ? 'var(--danger)' : 'var(--text-secondary)')}
        onMouseLeave={(e) => (e.currentTarget.style.color = hasFailure ? 'var(--danger)' : 'var(--text-tertiary)')}
      >
        <CaretRightOutlined style={{ fontSize: 9 }} />
        {hasFailure
          ? 'Reasoning (some steps failed)'
          : duration > 0
            ? `Thought for ${formatDuration(duration)}`
            : `${steps.length} reasoning step${steps.length === 1 ? '' : 's'}`}
      </button>
    )
  }

  // ------------------------------------------------------------------
  // 3. Expanded — full timeline
  // ------------------------------------------------------------------
  return (
    <div
      style={{
        border: '1px solid var(--border-hair)',
        borderRadius: 'var(--radius)',
        background: 'var(--bg-surface)',
        overflow: 'hidden',
      }}
    >
      <button
        onClick={() => setExpanded(false)}
        style={{
          width: '100%',
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          padding: '8px 12px',
          background: 'transparent',
          border: 'none',
          borderBottom: '1px solid var(--border-hair)',
          cursor: 'pointer',
          textAlign: 'left',
          color: 'var(--text-secondary)',
          fontSize: 12,
        }}
      >
        <CaretDownOutlined style={{ fontSize: 9 }} />
        <span style={{ fontStyle: 'italic' }}>
          {duration > 0
            ? `Thought for ${formatDuration(duration)}`
            : `${steps.length} reasoning step${steps.length === 1 ? '' : 's'}`}
        </span>
      </button>

      <div style={{ position: 'relative', padding: '8px 0' }}>
        {/* Vertical rail */}
        <div
          style={{
            position: 'absolute',
            top: 14,
            bottom: 14,
            left: 22,
            width: 1,
            background: 'var(--border-hair)',
          }}
        />
        {steps.map((step) => (
          <StepRow key={step.id} step={step} />
        ))}
      </div>
    </div>
  )
}

// ======================================================================
// Row + dot + spinner
// ======================================================================
function StepRow({ step }: { step: AgentStep }) {
  const [open, setOpen] = useState(false)
  const label = labelFor(step)
  const hasDetails = !!(step.tool_input || step.tool_output
    || Object.keys(step.details ?? {}).length > 0)
  const dur = stepDuration(step)
  const summary = step.summary && step.summary !== label ? step.summary : null

  return (
    <div>
      <div
        onClick={() => hasDetails && setOpen(!open)}
        style={{
          position: 'relative',
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          padding: '4px 12px 4px 36px',
          cursor: hasDetails ? 'pointer' : 'default',
          fontSize: 13,
          minHeight: 22,
        }}
      >
        <StepDot status={step.status} />

        <span
          style={{
            color: step.status === 'failed'
              ? 'var(--danger)'
              : 'var(--text-primary)',
          }}
        >
          {label}
        </span>

        {summary && (
          <span
            style={{
              color: 'var(--text-tertiary)',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              minWidth: 0,
            }}
          >
            · {summary}
          </span>
        )}

        {dur != null && (
          <span
            style={{
              marginLeft: 'auto',
              color: 'var(--text-tertiary)',
              fontSize: 11,
              fontFamily: 'var(--font-mono)',
            }}
          >
            {formatDuration(dur)}
          </span>
        )}
      </div>

      {open && hasDetails && (
        <div style={{ padding: '0 12px 8px 36px', fontSize: 12 }}>
          {step.tool_name && (
            <div
              style={{
                color: 'var(--text-secondary)',
                fontFamily: 'var(--font-mono)',
                marginBottom: 4,
              }}
            >
              tool: {step.tool_name}
            </div>
          )}
          {step.tool_input && <CodeBlock label="input" data={step.tool_input} />}
          {step.tool_output && <CodeBlock label="output" data={step.tool_output} />}
        </div>
      )}
    </div>
  )
}

function StepDot({ status }: { status: AgentStep['status'] }) {
  const base = {
    position: 'absolute' as const,
    left: 17,
    width: 11,
    height: 11,
    borderRadius: '50%',
    background: 'var(--bg-surface)',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
  }

  if (status === 'running') {
    return (
      <span style={{ ...base, border: '1.5px solid var(--accent)' }}>
        <span
          style={{
            width: 5,
            height: 5,
            borderRadius: '50%',
            background: 'var(--accent)',
            animation: 'dotPulse 1.2s ease-in-out infinite',
          }}
        />
        <style>{`
          @keyframes dotPulse {
            0%, 100% { opacity: 0.4; transform: scale(0.8); }
            50% { opacity: 1; transform: scale(1); }
          }
        `}</style>
      </span>
    )
  }
  if (status === 'complete') {
    return (
      <span style={{ ...base, background: 'var(--accent)', border: '1px solid var(--accent)' }}>
        <CheckOutlined style={{ fontSize: 7, color: 'white' }} />
      </span>
    )
  }
  if (status === 'failed') {
    return (
      <span style={{ ...base, background: 'var(--danger)', border: '1px solid var(--danger)' }}>
        <CloseOutlined style={{ fontSize: 7, color: 'white' }} />
      </span>
    )
  }
  return <span style={{ ...base, border: '1px solid var(--border-strong)' }} />
}

function ThinkingSpinner() {
  return (
    <span
      style={{
        display: 'inline-flex',
        gap: 3,
        alignItems: 'center',
      }}
    >
      {[0, 1, 2].map((i) => (
        <span
          key={i}
          style={{
            width: 4,
            height: 4,
            borderRadius: '50%',
            background: 'var(--text-secondary)',
            animation: `thinkDot 1.1s ease-in-out ${i * 0.15}s infinite`,
          }}
        />
      ))}
      <style>{`
        @keyframes thinkDot {
          0%, 80%, 100% { opacity: 0.25; transform: scale(0.85); }
          40% { opacity: 1; transform: scale(1); }
        }
        @media (prefers-reduced-motion: reduce) {
          [style*="thinkDot"] { animation: none !important; opacity: 0.7 !important; }
        }
      `}</style>
    </span>
  )
}

function CodeBlock({ label, data }: { label: string; data: any }) {
  return (
    <div style={{ marginTop: 4 }}>
      <div
        style={{
          fontSize: 11,
          color: 'var(--text-tertiary)',
          letterSpacing: '0.02em',
          marginBottom: 2,
        }}
      >
        {label}
      </div>
      <pre
        style={{
          margin: 0,
          padding: '8px 10px',
          background: 'var(--bg-muted)',
          border: '1px solid var(--border-hair)',
          borderRadius: 'var(--radius-sm)',
          overflowX: 'auto',
          fontSize: 11.5,
          lineHeight: 1.5,
        }}
      >
        {typeof data === 'string' ? data : JSON.stringify(data, null, 2)}
      </pre>
    </div>
  )
}
