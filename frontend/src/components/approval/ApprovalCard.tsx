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

const { TextArea } = Input

export interface ApprovalEvent {
  approval_id: string
  action_type: 'insert' | 'update' | 'delete' | 'api_call'
  target: string
  planned_query: string
  estimated_affected_count?: number
}

type Status = 'pending' | 'approved' | 'rejected' | 'executed' | 'failed'

interface Props {
  approval: ApprovalEvent
}

const ACCENT = {
  delete: 'var(--danger)',
  update: 'var(--warning)',
  insert: 'var(--accent)',
  api_call: 'var(--accent)',
} as const

export function ApprovalCard({ approval }: Props) {
  const qc = useQueryClient()
  const { message } = App.useApp()
  const [editing, setEditing] = useState(false)
  const [editedQuery, setEditedQuery] = useState(approval.planned_query)
  const [rejectMode, setRejectMode] = useState(false)
  const [rejectionReason, setRejectionReason] = useState('')
  const [status, setStatus] = useState<Status>('pending')

  const resolve = useMutation({
    mutationFn: async (payload: Partial<{ status: string; user_edit: string; rejection_reason: string }>) =>
      (await api.patch(`/conversations/approvals/${approval.approval_id}`, payload)).data,
    onSuccess: (data) => {
      setStatus(data.status)
      qc.invalidateQueries({ queryKey: ['messages'] })
    },
    onError: () => message.error('Failed to update approval'),
  })

  const highRisk = approval.action_type === 'delete'
    || (approval.estimated_affected_count ?? 0) > 100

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
      borderLeft: `3px solid ${ACCENT[approval.action_type]}`,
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
        <WarningOutlined style={{ color: ACCENT[approval.action_type] }} />
        <span style={{ fontWeight: 500, fontSize: 14 }}>Approval required</span>
        <Tag color={approval.action_type === 'delete' ? 'error' : approval.action_type === 'update' ? 'warning' : 'default'}
          style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
          {approval.action_type}
        </Tag>
        {approval.estimated_affected_count !== undefined && approval.estimated_affected_count !== null && (
          <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
            {approval.estimated_affected_count} rows
          </Tag>
        )}
      </div>

      <div style={{ padding: 14, display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
          Target: <code style={{
            background: 'var(--bg-muted)',
            padding: '1px 5px',
            borderRadius: 3,
            fontSize: 12,
          }}>{approval.target}</code>
        </div>

        <div>
          <div style={{
            fontSize: 11,
            color: 'var(--text-tertiary)',
            marginBottom: 4,
            letterSpacing: '0.02em',
          }}>
            Planned query
          </div>
          {editing ? (
            <TextArea
              value={editedQuery}
              onChange={(e) => setEditedQuery(e.target.value)}
              autoSize={{ minRows: 3, maxRows: 10 }}
              style={{ fontFamily: 'var(--font-mono)', fontSize: 12 }}
            />
          ) : (
            <pre style={{
              margin: 0,
              padding: '10px 12px',
              background: 'var(--bg-muted)',
              border: '1px solid var(--border-hair)',
              borderRadius: 'var(--radius-sm)',
              overflowX: 'auto',
              fontSize: 12,
              lineHeight: 1.5,
            }}>
              {approval.planned_query}
            </pre>
          )}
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
            <Button
              icon={<EditOutlined />}
              onClick={() => setEditing(!editing)}
            >
              {editing ? 'Cancel edit' : 'Edit'}
            </Button>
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
