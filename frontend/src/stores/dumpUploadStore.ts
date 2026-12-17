/**
 * Uploads running in this browser tab. Kept outside the page so moving to
 * another page of the app doesn't stop an upload; closing the tab asks first.
 */
import { create } from 'zustand'
import { sendFile, startOrResume, UploadAborted } from '@/lib/dumpUpload'

export interface LocalUpload {
  importId: string
  fileName: string
  sent: number
  total: number
  bytesPerSecond: number
  state: 'uploading' | 'paused' | 'error' | 'done'
  error?: string
}

interface UploadState {
  uploads: Record<string, LocalUpload>
  files: Record<string, File>
  controllers: Record<string, AbortController>
  start: (file: File, name: string, description: string) => Promise<string>
  resume: (importId: string, file?: File) => void
  pause: (importId: string) => void
  forget: (importId: string) => void
}

export const useDumpUploads = create<UploadState>((set, get) => {
  const run = async (importId: string) => {
    const file = get().files[importId]
    if (!file) return
    const controller = new AbortController()
    set((s) => ({
      controllers: { ...s.controllers, [importId]: controller },
      uploads: { ...s.uploads, [importId]: { ...s.uploads[importId], state: 'uploading', error: undefined } },
    }))
    try {
      // Ask the server where it is, then send the rest.
      const imp = await startOrResume(file, '', '')
      await sendFile(imp, file, (p) => set((s) => ({
        uploads: { ...s.uploads, [importId]: { ...s.uploads[importId], ...p } },
      })), controller.signal)
      set((s) => ({ uploads: { ...s.uploads, [importId]: { ...s.uploads[importId], state: 'done' } } }))
    } catch (err: any) {
      const paused = err instanceof UploadAborted
      set((s) => ({
        uploads: {
          ...s.uploads,
          [importId]: { ...s.uploads[importId], state: paused ? 'paused' : 'error',
                        error: paused ? undefined : String(err?.message ?? err) },
        },
      }))
    }
  }

  return {
    uploads: {},
    files: {},
    controllers: {},

    start: async (file, name, description) => {
      const imp = await startOrResume(file, name, description)
      set((s) => ({
        files: { ...s.files, [imp.id]: file },
        uploads: {
          ...s.uploads,
          [imp.id]: {
            importId: imp.id, fileName: file.name, sent: imp.received_bytes,
            total: file.size, bytesPerSecond: 0, state: 'uploading',
          },
        },
      }))
      void run(imp.id)
      return imp.id
    },

    resume: (importId, file) => {
      if (file) set((s) => ({ files: { ...s.files, [importId]: file } }))
      void run(importId)
    },

    pause: (importId) => get().controllers[importId]?.abort(),

    forget: (importId) => set((s) => {
      const { [importId]: _u, ...uploads } = s.uploads
      const { [importId]: _f, ...files } = s.files
      return { uploads, files }
    }),
  }
})

// Leaving the page while a file is still uploading would stop it.
if (typeof window !== 'undefined') {
  window.addEventListener('beforeunload', (e) => {
    const busy = Object.values(useDumpUploads.getState().uploads).some((u) => u.state === 'uploading')
    if (busy) {
      e.preventDefault()
      e.returnValue = ''
    }
  })
}
