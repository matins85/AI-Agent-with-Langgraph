import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Button, Tag, Dropdown, Popconfirm, App, Spin, Empty } from 'antd'
import {
  PlusOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
  EditOutlined,
  DeleteOutlined,
  MoreOutlined,
  DatabaseOutlined,
  CloudUploadOutlined,
} from '@ant-design/icons'
import { api } from '@/lib/api'
import type { DataSource } from '@/types'
import { DataSourceForm } from './DataSourceForm'
import { DumpImportList, DumpImportModal } from './DumpImports'

export function DataSourceList() {
  const qc = useQueryClient()
  const { message } = App.useApp()
  const [editing, setEditing] = useState<Partial<DataSource> | null>(null)
  const [creating, setCreating] = useState(false)
  const [restoring, setRestoring] = useState(false)

  // Poll the list while any source is still unsynced or has a stale
  // sync — that way the "Never synced" badge flips to "Synced X ago"
  // without the user refreshing. We stop polling once every active
  // source has both a last_schema_sync and a non-zero table_count.
  const { data = [], isLoading } = useQuery<DataSource[]>({
    queryKey: ['datasources'],
    queryFn: async () => {
      const resp = await api.get('/datasources/')
      return resp.data?.results ?? resp.data
    },
    refetchInterval: (query) => {
      const list = (query.state.data ?? []) as DataSource[]
      const anyUnsynced = list.some(
        (d) => d.is_active && (!d.last_schema_sync || d.table_count === 0),
      )
      return anyUnsynced ? 3000 : false
    },
  })

  const testConn = useMutation({
    mutationFn: async (id: string) =>
      (await api.post(`/datasources/${id}/test-connection`)).data,
    onSuccess: (r) => {
      // Always refresh the row — the test updates last_connection_status.
      qc.invalidateQueries({ queryKey: ['datasources'] })
      r?.success
        ? message.success(`Connected · ${r.version ?? 'ok'}`)
        : message.error(r?.error ?? 'Connection failed')
    },
  })

  const syncSchema = useMutation({
    mutationFn: async (id: string) => (await api.post(`/datasources/${id}/sync-schema`)).data,
    onSuccess: () => {
      message.success('Schema sync started — table count will update shortly')
      // Kick off the polling loop by invalidating; refetchInterval above
      // then keeps running every 3s until the sync finishes.
      qc.invalidateQueries({ queryKey: ['datasources'] })
    },
    onError: (err: any) =>
      message.error(err?.response?.data?.detail ?? 'Could not schedule sync'),
  })

  const del = useMutation({
    mutationFn: async (id: string) => api.delete(`/datasources/${id}`),
    onSuccess: () => {
      message.success('Deleted')
      qc.invalidateQueries({ queryKey: ['datasources'] })
    },
  })

  return (
    <div style={{ maxWidth: 920, margin: '0 auto', padding: '40px 32px' }}>
      <div style={{
        display: 'flex',
        alignItems: 'flex-end',
        justifyContent: 'space-between',
        marginBottom: 28,
      }}>
        <div>
          <h1>Data sources</h1>
          <div style={{ marginTop: 6, color: 'var(--text-secondary)' }}>
            Connections the agent can query. {data.length} registered.
          </div>
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <Button icon={<CloudUploadOutlined />} onClick={() => setRestoring(true)}>
            Restore from a dump
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => setCreating(true)}
          >
            Add source
          </Button>
        </div>
      </div>

      <DumpImportList />

      {isLoading && <Spin />}

      {!isLoading && data.length === 0 && (
        <div className="box" style={{ padding: 60, textAlign: 'center' }}>
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={
              <span style={{ color: 'var(--text-secondary)' }}>
                No data sources yet. Connect a database, or restore one from a dump file.
              </span>
            }
          />
        </div>
      )}

      <div style={{ display: 'grid', gap: 12 }}>
        {data.map((ds) => (
          <div key={ds.id} className="box" style={{ padding: 18 }}>
            <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
              <div style={{
                width: 36,
                height: 36,
                borderRadius: 'var(--radius)',
                background: 'var(--bg-muted)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                color: 'var(--text-secondary)',
                flexShrink: 0,
              }}>
                <DatabaseOutlined style={{ fontSize: 16 }} />
              </div>

              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <span style={{ fontSize: 15, fontWeight: 500 }}>{ds.name}</span>
                  <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>{ds.type}</Tag>
                  <StatusTag status={ds.last_connection_status} />
                  {!ds.is_active && (
                    <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>inactive</Tag>
                  )}
                </div>
                <div style={{
                  marginTop: 6,
                  color: 'var(--text-secondary)',
                  fontSize: 13,
                  lineHeight: 1.5,
                  overflow: 'hidden',
                  display: '-webkit-box',
                  WebkitLineClamp: 2,
                  WebkitBoxOrient: 'vertical',
                }}>
                  {ds.description || 'No description'}
                </div>
                <div style={{
                  marginTop: 10,
                  color: 'var(--text-tertiary)',
                  fontSize: 12,
                  display: 'flex',
                  gap: 14,
                }}>
                  <span>{ds.table_count} tables</span>
                  <span>
                    {ds.last_schema_sync
                      ? `Synced ${new Date(ds.last_schema_sync).toLocaleString()}`
                      : 'Never synced'}
                  </span>
                </div>
              </div>

              <Dropdown
                trigger={['click']}
                menu={{
                  items: [
                    {
                      key: 'test',
                      icon: <ThunderboltOutlined />,
                      label: 'Test connection',
                      onClick: () => testConn.mutate(ds.id),
                    },
                    {
                      key: 'sync',
                      icon: <ReloadOutlined />,
                      label: 'Sync schema',
                      onClick: () => syncSchema.mutate(ds.id),
                    },
                    { type: 'divider' },
                    {
                      key: 'edit',
                      icon: <EditOutlined />,
                      label: 'Edit',
                      onClick: () => setEditing(ds),
                    },
                    {
                      key: 'del',
                      icon: <DeleteOutlined />,
                      label: (
                        <Popconfirm
                          title="Delete this data source?"
                          onConfirm={() => del.mutate(ds.id)}
                          okText="Delete"
                          okButtonProps={{ danger: true }}
                        >
                          <span>Delete</span>
                        </Popconfirm>
                      ),
                      danger: true,
                    },
                  ],
                }}
              >
                <Button type="text" icon={<MoreOutlined />} />
              </Dropdown>
            </div>
          </div>
        ))}
      </div>

      {creating && <DataSourceForm open onClose={() => setCreating(false)} />}
      <DumpImportModal open={restoring} onClose={() => setRestoring(false)} />
      {editing && <DataSourceForm open onClose={() => setEditing(null)} initial={editing} />}
    </div>
  )
}

function StatusTag({ status }: { status: string }) {
  if (status === 'ok')
    return <Tag color="success" style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>connected</Tag>
  if (status === 'failed')
    return <Tag color="error" style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>failed</Tag>
  return <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>{status || 'untested'}</Tag>
}
