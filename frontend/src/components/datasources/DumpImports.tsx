/**
 * Restoring database dumps: the "Restore from a dump" dialog and the list
 * of restores with their progress, on the Data sources page.
 */
import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, App, Button, Input, Modal, Progress, Tag, Upload } from 'antd'
import { InboxOutlined } from '@ant-design/icons'
import { api } from '@/lib/api'
import { useDumpUploads, type LocalUpload } from '@/stores/dumpUploadStore'
import type { DatabaseImport, ImportStatus } from '@/types'

const ACTIVE: ImportStatus[] = ['queued', 'detecting', 'preparing', 'restoring', 'finishing']
const DONE: ImportStatus[] = ['ready', 'failed', 'cancelled']

export function formatBytes(n: number): string {
  if (!n) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)))
  const v = n / 1024 ** i
  return `${v >= 100 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`
}

function timeLeft(seconds: number): string {
  if (!isFinite(seconds) || seconds <= 0) return ''
  if (seconds < 60) return 'less than a minute left'
  if (seconds < 3600) return `about ${Math.round(seconds / 60)} min left`
  return `about ${(seconds / 3600).toFixed(1)} h left`
}

export const IMPORTS_KEY = ['dump-imports'] as const

export function useImports() {
  return useQuery<DatabaseImport[]>({
    queryKey: IMPORTS_KEY,
    queryFn: async () => (await api.get('/datasources/imports/')).data,
    refetchInterval: (q) => {
      const list = (q.state.data ?? []) as DatabaseImport[]
      return list.some((i) => !DONE.includes(i.status)) ? 2000 : false
    },
  })
}

/* ------------------------------------------------------------------ dialog */

export function DumpImportModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { message } = App.useApp()
  const qc = useQueryClient()
  const start = useDumpUploads((s) => s.start)
  const [file, setFile] = useState<File | null>(null)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    if (!file) return
    setBusy(true)
    try {
      await start(file, name.trim(), description.trim())
      qc.invalidateQueries({ queryKey: IMPORTS_KEY })
      setFile(null); setName(''); setDescription('')
      onClose()
    } catch (err: any) {
      message.error(err?.response?.data?.detail ?? 'The upload could not start.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      open={open}
      onCancel={onClose}
      title="Restore from a database dump"
      okText="Upload and restore"
      onOk={submit}
      okButtonProps={{ disabled: !file, loading: busy }}
      width={560}
      destroyOnClose
    >
      <p style={{ color: 'var(--text-secondary)', marginTop: 0 }}>
        The dump is restored into a database of its own and becomes a data source the agent can query.
      </p>
      <Upload.Dragger
        multiple={false}
        showUploadList={false}
        beforeUpload={(f) => { setFile(f); return false }}
        style={{ padding: '4px 0' }}
      >
        <p className="ant-upload-drag-icon"><InboxOutlined /></p>
        {file ? (
          <p className="ant-upload-text">
            <strong>{file.name}</strong> · {formatBytes(file.size)}
          </p>
        ) : (
          <p className="ant-upload-text">Drop a dump file here, or click to choose one</p>
        )}
        <p className="ant-upload-hint" style={{ padding: '0 18px' }}>
          PostgreSQL (pg_dump, any format), MySQL / MariaDB (mysqldump), SQLite (database file or .dump),
          MongoDB (mongodump). Compressed (.gz .bz2 .xz .zst) or packed in .zip / .tar is fine.
          Any size: large files upload in pieces and can be resumed.
        </p>
      </Upload.Dragger>

      <div style={{ display: 'grid', gap: 12, marginTop: 16 }}>
        <label>
          <div className="dump-label">Name (optional)</div>
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={file ? file.name.replace(/(\.[a-z0-9]{1,8})+$/i, '') : 'Made from the file name'}
            maxLength={128}
          />
        </label>
        <label>
          <div className="dump-label">What's in it? (optional)</div>
          <Input.TextArea
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="e.g. Sales and customers from the shop, 2020–2026. Helps the agent choose this source."
            autoSize={{ minRows: 2, maxRows: 4 }}
          />
        </label>
      </div>
    </Modal>
  )
}

/* ------------------------------------------------------------------ list */

export function DumpImportList() {
  const { data = [] } = useImports()
  const qc = useQueryClient()
  const local = useDumpUploads((s) => s.uploads)
  const seenReady = useRef<Set<string>>(new Set())

  // A restore that just finished created a data source: refresh that list.
  useEffect(() => {
    let changed = false
    for (const imp of data) {
      if (imp.status === 'ready' && !seenReady.current.has(imp.id)) {
        seenReady.current.add(imp.id)
        changed = true
      }
    }
    if (changed) qc.invalidateQueries({ queryKey: ['datasources'] })
  }, [data, qc])

  // Keep the list current while a local upload moves on.
  useEffect(() => {
    if (Object.values(local).some((u) => u.state === 'done')) {
      qc.invalidateQueries({ queryKey: IMPORTS_KEY })
    }
  }, [local, qc])

  const visible = data.filter((i) => !(i.status === 'cancelled' && !local[i.id]))
  if (!visible.length) return null

  return (
    <section style={{ marginBottom: 28 }} aria-label="Restores from dump files">
      <h2 className="dump-heading">Restores</h2>
      <div style={{ display: 'grid', gap: 10 }}>
        {visible.map((imp) => <ImportCard key={imp.id} imp={imp} upload={local[imp.id]} />)}
      </div>
    </section>
  )
}

function statusTag(imp: DatabaseImport, upload?: LocalUpload) {
  const style = { borderRadius: 4, margin: 0, fontSize: 11 }
  if (imp.status === 'uploading') {
    if (upload?.state === 'uploading') return <Tag color="processing" style={style}>uploading</Tag>
    return <Tag color="warning" style={style}>upload stopped</Tag>
  }
  if (ACTIVE.includes(imp.status)) return <Tag color="processing" style={style}>{imp.status_label.toLowerCase()}</Tag>
  if (imp.status === 'ready') return <Tag color="success" style={style}>ready</Tag>
  if (imp.status === 'failed') return <Tag color="error" style={style}>failed</Tag>
  return <Tag style={style}>{imp.status_label.toLowerCase()}</Tag>
}

function ImportCard({ imp, upload }: { imp: DatabaseImport; upload?: LocalUpload }) {
  const { message } = App.useApp()
  const qc = useQueryClient()
  const { pause, resume, forget } = useDumpUploads.getState()
  const [showWarnings, setShowWarnings] = useState(false)
  const pick = useRef<HTMLInputElement>(null)

  const act = useMutation({
    mutationFn: async (action: 'cancel' | 'retry' | 'remove') => {
      if (action === 'remove') return api.delete(`/datasources/imports/${imp.id}`)
      return api.post(`/datasources/imports/${imp.id}/${action}`)
    },
    onSuccess: (_r, action) => {
      if (action !== 'retry') { pause(imp.id); forget(imp.id) }
      qc.invalidateQueries({ queryKey: IMPORTS_KEY })
    },
    onError: (err: any) => message.error(err?.response?.data?.detail ?? 'That did not work. Try again.'),
  })

  const onPicked = (f?: File) => {
    if (!f) return
    if (f.size !== imp.size_bytes || f.name !== imp.original_filename) {
      message.error(`That isn't the same file. Choose "${imp.original_filename}" (${formatBytes(imp.size_bytes)}).`)
      return
    }
    useDumpUploads.setState((s) => ({
      uploads: { ...s.uploads, [imp.id]: {
        importId: imp.id, fileName: f.name, sent: imp.received_bytes, total: f.size,
        bytesPerSecond: 0, state: 'uploading' } },
    }))
    resume(imp.id, f)
  }

  const uploading = imp.status === 'uploading'
  const sent = upload?.sent ?? imp.received_bytes
  const pct = uploading ? sent / Math.max(imp.size_bytes, 1) : imp.progress

  return (
    <div className="box" style={{ padding: '14px 18px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <span style={{ fontWeight: 500 }}>{imp.datasource_name || imp.name || imp.original_filename}</span>
        {statusTag(imp, upload)}
        <span style={{ color: 'var(--text-tertiary)', fontSize: 12 }}>
          {imp.original_filename} · {formatBytes(imp.size_bytes)}
          {imp.detected_format ? ` · ${imp.detected_format}` : ''}
        </span>
      </div>

      {/* Uploading */}
      {uploading && (
        <div style={{ marginTop: 10 }}>
          <Progress percent={Math.floor(pct * 100)} size="small" showInfo={false}
                    status={upload?.state === 'error' ? 'exception' : 'active'} />
          <div className="dump-meta">
            {upload?.state === 'uploading'
              ? <>Uploading {formatBytes(sent)} of {formatBytes(imp.size_bytes)}
                  {upload.bytesPerSecond > 0 && <> · {formatBytes(upload.bytesPerSecond)}/s · {timeLeft((imp.size_bytes - sent) / upload.bytesPerSecond)}</>}
                  {' '}· keep this tab open</>
              : upload?.state === 'error'
                ? <span style={{ color: 'var(--danger)' }}>{upload.error}</span>
                : <>Stopped at {formatBytes(sent)} of {formatBytes(imp.size_bytes)}.
                    {!upload && ' Choose the same file to carry on from there.'}</>}
          </div>
        </div>
      )}

      {/* Restoring */}
      {ACTIVE.includes(imp.status) && (
        <div style={{ marginTop: 10 }}>
          {imp.progress > 0 && <Progress percent={Math.floor(imp.progress * 100)} size="small" status="active" />}
          <div className="dump-meta">{imp.stage || imp.status_label}</div>
        </div>
      )}

      {/* Finished */}
      {imp.status === 'ready' && (
        <div className="dump-meta" style={{ marginTop: 8 }}>
          Ready as the data source <strong>{imp.datasource_name ?? 'deleted'}</strong>.
          {imp.stage && imp.stage !== 'Ready' && <> {imp.stage.replace(/^Ready\.\s*/, '')}</>}
          {imp.warning_count > 0 && (
            <>
              {' '}
              <button type="button" className="dump-link" onClick={() => setShowWarnings((v) => !v)}>
                {imp.warning_count} statement{imp.warning_count === 1 ? ' was' : 's were'} skipped
              </button>
            </>
          )}
        </div>
      )}
      {showWarnings && imp.warnings.length > 0 && (
        <ul className="dump-warnings">
          {imp.warnings.map((w, i) => <li key={i}>{w}</li>)}
        </ul>
      )}
      {imp.status === 'failed' && (
        <Alert type="error" showIcon style={{ marginTop: 10 }} message={imp.error || 'The restore failed.'} />
      )}

      {/* Actions */}
      <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
        {uploading && upload?.state === 'uploading' && (
          <Button size="small" onClick={() => pause(imp.id)}>Pause</Button>
        )}
        {uploading && upload && upload.state !== 'uploading' && (
          <Button size="small" type="primary" onClick={() => resume(imp.id)}>Continue upload</Button>
        )}
        {uploading && !upload && (
          <>
            <Button size="small" type="primary" onClick={() => pick.current?.click()}>Choose the file to continue</Button>
            <input ref={pick} type="file" hidden onChange={(e) => onPicked(e.target.files?.[0])} />
          </>
        )}
        {(uploading || ACTIVE.includes(imp.status)) && (
          <Button size="small" danger onClick={() => act.mutate('cancel')} loading={act.isPending}>Cancel</Button>
        )}
        {/* Retry helps when the dump was recognised but something else stopped
            it (e.g. a database service was down); an unreadable file would just fail again. */}
        {imp.status === 'failed' && imp.detected_format && (
          <Button size="small" onClick={() => act.mutate('retry')} loading={act.isPending}>Retry</Button>
        )}
        {DONE.includes(imp.status) && (
          <Button size="small" type="text" onClick={() => act.mutate('remove')} loading={act.isPending}>
            {imp.status === 'ready' ? 'Hide' : 'Remove'}
          </Button>
        )}
      </div>
    </div>
  )
}
