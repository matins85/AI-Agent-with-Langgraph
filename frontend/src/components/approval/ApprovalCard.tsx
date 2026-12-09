import { useState } from 'react'
import { Button, Tag, Input, App } from 'antd'
import {
  WarningOutlined,
  CheckOutlined,
  CloseOutlined,
  EditOutlined,
} from '@ant-design/icons'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { useChatStore } from '@/stores/chatStore'

const { TextArea } = Input

export interface ApprovalEvent {
  approval_id: string
  action_type: string            // "<target_type>:<action>"
  action?: string                // insert / update / delete / archive / ...
  target_type?: string
  target: string
  description?: string           // plain-English summary of the change
  planned_query: any             // technical detail (shown on request)
  editable?: boolean
  affected_rows_preview?: Record<string, any>[]
  estimated_affected_count?: number | null
  status?: Status
}

export type Status = 'pending' | 'approved' | 'rejected' | 'executed' | 'failed'

interface Props {
  approval: ApprovalEvent
}

function accentFor(action: string) {
  if (action === 'delete') return 'var(--danger)'
  if (action === 'update' || action === 'archive' || action === 'disable') return 'var(--warning)'
  return 'var(--accent)'
}

function asText(v: any): string {
  return typeof v === 'string' ? v : JSON.stringify(v ?? '', null, 2)
}

export function ApprovalCard({ approval }: Props) {
  const qc = useQueryClient()
  const { message } = App.useApp()
  const action = approval.action || (approval.action_type || '').split(':').pop() || 'change'
  const accent = accentFor(action)
  const [editing, setEditing] = useState(false)
  const [showDetails, setShowDetails] = useState(false)
  const [editedQuery, setEditedQuery] = useState(asText(approval.planned_query))
  const [rejectMode, setRejectMode] = useState(false)
  const [rejectionReason, setRejectionReason] = useState('')
  const [status, setStatus] = useState<Status>(approval.status || 'pending')
  const appendMessage = useChatStore((st) => st.appendMessage)

  const resolve = useMutation({
    mutationFn: async (payload: Partial<{ status: string; user_edit: string; rejection_reason: string }>) =>
      (await api.patch(`/conversations/approvals/${approval.approval_id}`, payload)).data,
    onSuccess: (data) => {
      setStatus(data.status)
      useChatStore.getState().setApprovalStatus(approval.approval_id, data.status)
      // Show the outcome right away (the chat doesn't refetch history).
      if (data.result_message) appendMessage(data.result_message)
      qc.invalidateQueries({ queryKey: ['messages'] })
    },
    onError: () => message.error('Failed to update approval'),
  })

  const highRisk = action === 'delete'
    || (approval.estimated_affected_count ?? 0) > 100
  const previewRows = (approval.affected_rows_preview ?? []).slice(0, 5)
  const previewCols = previewRows.length ? Object.keys(previewRows[0]).slice(0, 6) : []

  if (status !== 'pending') {
    return (
      <div className="box" style={{
        padding: '10px 14px',
        display: 'flex',
        alignItems: 'center',
        gap: 10,
      }}>
        <Tag
          color={
            status === 'executed' ? 'success'
            : status === 'rejected' ? 'default'
            : status === 'failed' ? 'error'
            : 'warning'
          }
          style={{ borderRadius: 4, margin: 0, fontSize: 11 }}
        >
          {status}
        </Tag>
        <span style={{ color: 'var(--text-secondary)', fontSize: 13 }}>
          {approval.description ? `${approval.description} ` : ''}
          {status === 'executed' && 'Change was applied.'}
          {status === 'rejected' && 'You rejected this change.'}
          {status === 'approved' && 'Approved — executing…'}
          {status === 'failed' && 'Execution failed.'}
        </span>
      </div>
    )
  }

  return (
    <div style={{
      border: '1px solid var(--border-hair)',
      borderLeft: `3px solid ${accent}`,
      borderRadius: 'var(--radius)',
      background: 'var(--bg-surface)',
      overflow: 'hidden',
    }}>
      <div style={{
        padding: '12px 14px',
        display: 'flex',
        alignItems: 'center',
        gap: 10,
        borderBottom: '1px solid var(--border-hair)',
      }}>
        <WarningOutlined style={{ color: accent }} />
        <span style={{ fontWeight: 500, fontSize: 14 }}>Approval required</span>
        <Tag color={action === 'delete' ? 'error' : action === 'update' ? 'warning' : 'default'}
          style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
          {action}
        </Tag>
        {approval.estimated_affected_count !== undefined && approval.estimated_affected_count !== null && (
          <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
            {approval.estimated_affected_count} record{approval.estimated_affected_count === 1 ? '' : 's'}
          </Tag>
        )}
      </div>

      <div style={{ padding: 14, display: 'flex', flexDirection: 'column', gap: 10 }}>
        {approval.description && (
          <div style={{ fontSize: 14, color: 'var(--text-primary)' }}>{approval.description}</div>
        )}
        <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
          Nothing has changed yet. Review and approve or reject.
        </div>

        {previewRows.length > 0 && (
          <div style={{ overflowX: 'auto', border: '1px solid var(--border-hair)', borderRadius: 'var(--radius-sm)' }}>
            <table className="approval-preview">
              <thead><tr>{previewCols.map((c) => <th key={c}>{c}</th>)}</tr></thead>
              <tbody>
                {previewRows.map((r, i) => (
                  <tr key={i}>{previewCols.map((c) => <td key={c}>{String(r[c] ?? '')}</td>)}</tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <div>
          <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setShowDetails(!showDetails)}>
            {showDetails ? 'Hide details' : 'Show details'}
          </Button>
          {(showDetails || editing) && (editing ? (
            <TextArea
              value={editedQuery}
              onChange={(e) => setEditedQuery(e.target.value)}
              autoSize={{ minRows: 3, maxRows: 10 }}
              style={{ fontFamily: 'var(--font-mono)', fontSize: 12, marginTop: 6 }}
            />
          ) : (
            <pre style={{
              margin: '6px 0 0',
              padding: '10px 12px',
              background: 'var(--bg-muted)',
              border: '1px solid var(--border-hair)',
              borderRadius: 'var(--radius-sm)',
              overflowX: 'auto',
              fontSize: 12,
              lineHeight: 1.5,
            }}>
              {asText(approval.planned_query)}
            </pre>
          ))}
        </div>

        {rejectMode ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <TextArea
              placeholder="Why are you rejecting? Helps the agent learn."
              value={rejectionReason}
              onChange={(e) => setRejectionReason(e.target.value)}
              rows={2}
            />
            <div style={{ display: 'flex', gap: 8 }}>
              <Button
                danger
                type="primary"
                onClick={() => resolve.mutate({ status: 'rejected', rejection_reason: rejectionReason })}
                loading={resolve.isPending}
              >
                Confirm rejection
              </Button>
              <Button onClick={() => setRejectMode(false)}>Cancel</Button>
            </div>
          </div>
        ) : (
          <div style={{ display: 'flex', gap: 8 }}>
            <Button
              type="primary"
              icon={<CheckOutlined />}
              onClick={() => resolve.mutate({
                status: 'approved',
                user_edit: editing ? editedQuery : '',
              })}
              loading={resolve.isPending}
            >
              {editing ? 'Approve edited' : 'Approve'}
            </Button>
            {approval.editable && (
              <Button
                icon={<EditOutlined />}
                onClick={() => setEditing(!editing)}
              >
                {editing ? 'Cancel edit' : 'Edit'}
              </Button>
            )}
            <Button
              type="text"
              icon={<CloseOutlined />}
              onClick={() => setRejectMode(true)}
            >
              Reject
            </Button>
          </div>
        )}

        {highRisk && (
          <div style={{
            fontSize: 12,
            color: 'var(--danger)',
            paddingTop: 2,
          }}>
            High-impact change. Review carefully before approving.
          </div>
        )}
      </div>
    </div>
  )
}
