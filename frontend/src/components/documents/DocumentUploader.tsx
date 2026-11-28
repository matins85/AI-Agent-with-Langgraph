import { Upload, App } from 'antd'
import { InboxOutlined } from '@ant-design/icons'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'

const { Dragger } = Upload

export function DocumentUploader() {
  const qc = useQueryClient()
  const { message } = App.useApp()

  const upload = useMutation({
    mutationFn: async (file: File) => {
      const form = new FormData()
      form.append('title', file.name)
      form.append('file', file)
      return (await api.post('/documents/', form, {
        headers: { 'Content-Type': 'multipart/form-data' },
      })).data
    },
    onSuccess: () => {
      message.success('Upload started — processing in background')
      qc.invalidateQueries({ queryKey: ['documents'] })
    },
    onError: (err: any) => message.error(err?.response?.data?.detail ?? 'Upload failed'),
  })

  return (
    <Dragger
      multiple
      showUploadList={false}
      customRequest={({ file, onSuccess }) => {
        upload.mutate(file as File, {
          onSuccess: () => onSuccess?.(null),
        })
      }}
      style={{
        background: 'var(--bg-surface)',
        border: '1px dashed var(--border-strong)',
        borderRadius: 'var(--radius)',
      }}
    >
      <p style={{ marginBottom: 12 }}>
        <InboxOutlined style={{ fontSize: 32, color: 'var(--text-tertiary)' }} />
      </p>
      <p style={{ fontSize: 15, fontWeight: 500, marginBottom: 4 }}>
        Drop files here or click to browse
      </p>
      <p style={{ color: 'var(--text-tertiary)', fontSize: 13, margin: 0 }}>
        PDF, DOCX, XLSX, CSV, Markdown · processed in the background
      </p>
    </Dragger>
  )
}
