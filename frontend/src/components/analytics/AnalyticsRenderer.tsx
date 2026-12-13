/**
 * Renders chart and table attachments from an assistant message.
 *
 * Border-box aesthetic: hairline-bordered containers, no shadows,
 * palette drawn from CSS vars so it harmonises with the chrome.
 */
import { Button, Table as AntdTable } from 'antd'
import { DownloadOutlined } from '@ant-design/icons'
import {
  LineChart, Line, BarChart, Bar,
  XAxis, YAxis, Tooltip, Legend, CartesianGrid,
  ResponsiveContainer,
} from 'recharts'
import { ChartCard, type ChartSpec } from './ChartCard'

interface Attachment extends Partial<ChartSpec> {
  kind: string
  columns?: string[]
  rows?: any[]
  x?: string
  y?: string[]
  data?: any[]
  /** Set when a question was answered in parts: the part's label and position. */
  title?: string
  part?: number
}

interface Props {
  attachments: Attachment[]
}

// Chart palette tuned to the warm neutrals in the chrome
const PALETTE = ['#2B5F3F', '#C78A37', '#7A5B8F', '#4F7CAC', '#B04547', '#5C7055']

export function AnalyticsRenderer({ attachments }: Props) {
  if (!attachments?.length) return null
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      {[...attachments]
        // Parts in order; within a part, the chart above its table.
        .sort((a, b) => (a.part ?? 0) - (b.part ?? 0)
          || Number(a.kind === 'table') - Number(b.kind === 'table'))
        .map((att, i) => <AttachmentCard key={i} attachment={att} />)}
    </div>
  )
}

function AttachmentCard({ attachment }: { attachment: Attachment }) {
  if (attachment.kind === 'chart') return <ChartCard spec={attachment as ChartSpec} />
  if (attachment.kind === 'table') return <TableCard attachment={attachment} />
  if (attachment.kind === 'bar_chart') return <BarCard attachment={attachment} />
  if (attachment.kind === 'line_chart') return <LineCard attachment={attachment} />
  return null
}

function TableCard({ attachment }: { attachment: Attachment }) {
  const rows = attachment.rows ?? []
  const cols = attachment.columns ?? Object.keys(rows[0] ?? {})
  if (!rows.length) return null

  const download = () => {
    const csv = [
      cols.join(','),
      ...rows.map((r) => cols.map((c) => JSON.stringify(r[c] ?? '')).join(',')),
    ].join('\n')
    const blob = new Blob([csv], { type: 'text/csv' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `${(attachment.title || 'data').replace(/[^\w-]+/g, '_').slice(0, 60)}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }

  const columns = cols.map((c) => ({
    title: c,
    dataIndex: c,
    key: c,
    render: (v: any) =>
      v === null
        ? <span style={{ color: 'var(--text-tertiary)' }}>null</span>
        : <span style={{ fontFamily: 'var(--font-mono)', fontSize: 12.5 }}>{String(v)}</span>,
  }))

  return (
    <div className="box" style={{ overflow: 'hidden' }}>
      <div style={{
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        padding: '8px 14px',
        borderBottom: '1px solid var(--border-hair)',
        fontSize: 12,
        color: 'var(--text-secondary)',
      }}>
        <span>
          {attachment.title && (
            <strong style={{ fontWeight: 600, color: 'var(--text-primary)', marginRight: 8 }}>
              {attachment.title}
            </strong>
          )}
          {rows.length} row{rows.length === 1 ? '' : 's'}
        </span>
        <Button size="small" type="text" icon={<DownloadOutlined />} onClick={download}>CSV</Button>
      </div>
      <AntdTable
        size="small"
        dataSource={rows.slice(0, 100).map((r, i) => ({ ...r, key: i }))}
        columns={columns}
        pagination={false}
        scroll={{ y: 320 }}
        style={{ background: 'transparent' }}
      />
    </div>
  )
}

function BarCard({ attachment }: { attachment: Attachment }) {
  const { x, y = [], data = [] } = attachment
  return (
    <div className="box" style={{ padding: 14 }}>
      <ResponsiveContainer width="100%" height={260}>
        <BarChart data={data} margin={{ top: 10, right: 20, bottom: 28, left: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border-hair)" />
          <XAxis dataKey={x} tick={{ fontSize: 11, fill: 'var(--text-secondary)' }} />
          <YAxis tick={{ fontSize: 11, fill: 'var(--text-secondary)' }} />
          <Tooltip
            contentStyle={{
              background: 'var(--bg-surface)',
              border: '1px solid var(--border-hair)',
              borderRadius: 6,
              fontSize: 12,
            }}
          />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {y.map((key, i) => (
            <Bar key={key} dataKey={key} fill={PALETTE[i % PALETTE.length]} radius={[3, 3, 0, 0]} />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

function LineCard({ attachment }: { attachment: Attachment }) {
  const { x, y = [], data = [] } = attachment
  return (
    <div className="box" style={{ padding: 14 }}>
      <ResponsiveContainer width="100%" height={260}>
        <LineChart data={data} margin={{ top: 10, right: 20, bottom: 28, left: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border-hair)" />
          <XAxis dataKey={x} tick={{ fontSize: 11, fill: 'var(--text-secondary)' }} />
          <YAxis tick={{ fontSize: 11, fill: 'var(--text-secondary)' }} />
          <Tooltip
            contentStyle={{
              background: 'var(--bg-surface)',
              border: '1px solid var(--border-hair)',
              borderRadius: 6,
              fontSize: 12,
            }}
          />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {y.map((key, i) => (
            <Line
              key={key}
              type="monotone"
              dataKey={key}
              stroke={PALETTE[i % PALETTE.length]}
              strokeWidth={2}
              dot={{ r: 2 }}
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  )
}
