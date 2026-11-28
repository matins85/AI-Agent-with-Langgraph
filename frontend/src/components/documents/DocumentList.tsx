import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Tag, Button, Popconfirm, Empty, App } from 'antd'
import {
  FileTextOutlined,
  DeleteOutlined,
  LoadingOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  ClockCircleOutlined,
} from '@ant-design/icons'
import { api } from '@/lib/api'

interface Document {
  id: string
  title: string
  status: 'pending' | 'processing' | 'ready' | 'failed'
  mime_type: string
  size_bytes: number
  page_count?: number
  chunk_count: number
  error_message?: string
  created_at: string
}

export function DocumentList() {
  const qc = useQueryClient()
  const { message } = App.useApp()

  const { data = [], isLoading } = useQuery<Document[]>({
    queryKey: ['documents'],
    queryFn: async () => {
      const resp = await api.get('/documents/')
      return resp.data?.results ?? resp.data
    },
    refetchInterval: (query) => {
      const docs = (query.state.data as Document[]) ?? []
      return docs.some((d) => d.status === 'pending' || d.status === 'processing') ? 3000 : false
    },
  })

  const del = useMutation({
    mutationFn: async (id: string) => api.delete(`/documents/${id}`),
    onSuccess: () => {
      message.success('Deleted')
      qc.invalidateQueries({ queryKey: ['documents'] })
    },
  })

  if (isLoading) return null
  if (data.length === 0) {
    return (
      <div className="box" style={{ padding: 40, textAlign: 'center' }}>
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={<span style={{ color: 'var(--text-secondary)' }}>No documents yet</span>}
        />
      </div>
    )
  }

  return (
    <div className="box" style={{ overflow: 'hidden' }}>
      {data.map((doc, i) => (
        <div
          key={doc.id}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 14,
            padding: '12px 16px',
            borderTop: i === 0 ? 'none' : '1px solid var(--border-hair)',
          }}
        >
          <FileTextOutlined style={{ fontSize: 18, color: 'var(--text-tertiary)' }} />

          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
            }}>
              <span style={{
                fontWeight: 500,
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                maxWidth: '100%',
              }}>
                {doc.title}
              </span>
              <StatusTag status={doc.status} />
            </div>
            <div style={{
              color: 'var(--text-tertiary)',
              fontSize: 12,
              marginTop: 2,
            }}>
              {(doc.size_bytes / 1024).toFixed(0)} KB
              {doc.chunk_count > 0 && ` · ${doc.chunk_count} chunks`}
              {doc.page_count && ` · ${doc.page_count} pages`}
              {doc.error_message && ` · ${doc.error_message}`}
            </div>
          </div>

          <Popconfirm
            title="Delete this document?"
            onConfirm={() => del.mutate(doc.id)}
            okText="Delete"
            okButtonProps={{ danger: true }}
          >
            <Button type="text" icon={<DeleteOutlined />} />
          </Popconfirm>
        </div>
      ))}
    </div>
  )
}

function StatusTag({ status }: { status: Document['status'] }) {
  const common = { borderRadius: 4, margin: 0, fontSize: 11 }
  if (status === 'ready')
    return <Tag color="success" icon={<CheckCircleOutlined />} style={common}>ready</Tag>
  if (status === 'failed')
    return <Tag color="error" icon={<CloseCircleOutlined />} style={common}>failed</Tag>
  if (status === 'processing')
    return <Tag color="warning" icon={<LoadingOutlined />} style={common}>processing</Tag>
  return <Tag icon={<ClockCircleOutlined />} style={common}>pending</Tag>
}
