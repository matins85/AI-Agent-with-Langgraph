import { DocumentUploader } from '@/components/documents/DocumentUploader'
import { DocumentList } from '@/components/documents/DocumentList'

export function DocumentsPage() {
  return (
    <div style={{ overflow: 'auto', height: '100%' }}>
      <div style={{ maxWidth: 920, margin: '0 auto', padding: '40px 32px' }}>
        <div style={{ marginBottom: 28 }}>
          <h1>Documents</h1>
          <div style={{ marginTop: 6, color: 'var(--text-secondary)' }}>
            Uploaded files are chunked, embedded, and made searchable to the agent.
          </div>
        </div>

        <div style={{ marginBottom: 24 }}>
          <DocumentUploader />
        </div>

        <DocumentList />
      </div>
    </div>
  )
}
