/**
 * Sidebar list of the user's conversations, newest activity first, with
 * pinned ones on top. Click to open; the ⋯ menu renames, pins or deletes.
 */
import { useMemo, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { App, Button, Dropdown, Input } from 'antd'
import { MoreOutlined, PushpinFilled } from '@ant-design/icons'
import dayjs from 'dayjs'
import { api } from '@/lib/api'
import type { Conversation } from '@/types'

export const CONVERSATIONS_KEY = ['conversations'] as const

interface Page {
  results: Conversation[]
  next: string | null
}

/** Which heading a conversation sits under, from its last activity. */
function groupOf(c: Conversation): string {
  if (c.is_pinned) return 'Pinned'
  const when = dayjs(c.last_message_at ?? c.updated_at)
  const today = dayjs().startOf('day')
  if (!when.isBefore(today)) return 'Today'
  if (!when.isBefore(today.subtract(1, 'day'))) return 'Yesterday'
  if (!when.isBefore(today.subtract(7, 'day'))) return 'Previous 7 days'
  if (!when.isBefore(today.subtract(30, 'day'))) return 'Previous 30 days'
  return when.format('MMMM YYYY')
}

export function ConversationList() {
  const navigate = useNavigate()
  const { conversationId } = useParams()
  const qc = useQueryClient()
  const { modal, message } = App.useApp()
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [draft, setDraft] = useState('')

  const query = useInfiniteQuery({
    queryKey: CONVERSATIONS_KEY,
    initialPageParam: 1,
    queryFn: async ({ pageParam }) =>
      (await api.get<Page>('/conversations/', { params: { page: pageParam } })).data,
    getNextPageParam: (last, all) => (last.next ? all.length + 1 : undefined),
    staleTime: 10_000,
  })

  const refresh = () => qc.invalidateQueries({ queryKey: CONVERSATIONS_KEY })

  const update = useMutation({
    mutationFn: async ({ id, patch }: { id: string; patch: Partial<Conversation> }) =>
      (await api.patch(`/conversations/${id}`, patch)).data,
    onSuccess: refresh,
    onError: () => message.error("Couldn't save that change. Try again."),
  })

  const remove = useMutation({
    mutationFn: async (id: string) => api.delete(`/conversations/${id}`),
    onSuccess: (_d, id) => {
      refresh()
      if (id === conversationId) navigate('/chat')
    },
    onError: () => message.error("Couldn't delete the conversation. Try again."),
  })

  const groups = useMemo(() => {
    const out: { label: string; items: Conversation[] }[] = []
    for (const c of query.data?.pages.flatMap((p) => p.results) ?? []) {
      const label = groupOf(c)
      const g = out.find((x) => x.label === label)
      if (g) g.items.push(c)
      else out.push({ label, items: [c] })
    }
    return out
  }, [query.data])

  const saveRename = (c: Conversation) => {
    const title = draft.trim()
    setRenamingId(null)
    if (title && title !== c.title) update.mutate({ id: c.id, patch: { title } })
  }

  const confirmDelete = (c: Conversation) =>
    modal.confirm({
      title: 'Delete this conversation?',
      content: `"${c.title}" and all its messages will be deleted. This can't be undone.`,
      okText: 'Delete',
      okButtonProps: { danger: true },
      onOk: () => remove.mutateAsync(c.id),
    })

  if (query.isLoading) {
    return <div className="conv-empty">Loading conversations…</div>
  }
  if (query.isError) {
    return (
      <div className="conv-empty">
        Couldn't load your conversations.{' '}
        <a onClick={() => query.refetch()}>Try again</a>
      </div>
    )
  }
  if (groups.length === 0) {
    return <div className="conv-empty">Your conversations will appear here.</div>
  }

  return (
    <nav className="conv-list" aria-label="Conversations">
      {groups.map((g) => (
        <section key={g.label}>
          <h3 className="conv-group">{g.label}</h3>
          {g.items.map((c) =>
            renamingId === c.id ? (
              <Input
                key={c.id}
                size="small"
                autoFocus
                value={draft}
                maxLength={256}
                onChange={(e) => setDraft(e.target.value)}
                onPressEnter={() => saveRename(c)}
                onBlur={() => saveRename(c)}
                onKeyDown={(e) => e.key === 'Escape' && setRenamingId(null)}
                className="conv-rename"
              />
            ) : (
              <div
                key={c.id}
                className={`conv-item${c.id === conversationId ? ' is-active' : ''}`}
              >
                <button
                  type="button"
                  className="conv-open"
                  title={c.title}
                  onClick={() => navigate(`/chat/${c.id}`)}
                  aria-current={c.id === conversationId ? 'page' : undefined}
                >
                  {c.is_pinned && <PushpinFilled className="conv-pin" aria-label="Pinned" />}
                  <span className="conv-title">{c.title || 'New conversation'}</span>
                </button>
                <Dropdown
                  trigger={['click']}
                  placement="bottomRight"
                  menu={{
                    items: [
                      { key: 'rename', label: 'Rename' },
                      { key: 'pin', label: c.is_pinned ? 'Unpin' : 'Pin to top' },
                      { type: 'divider' },
                      { key: 'delete', label: 'Delete', danger: true },
                    ],
                    onClick: ({ key, domEvent }) => {
                      domEvent.stopPropagation()
                      if (key === 'rename') { setDraft(c.title); setRenamingId(c.id) }
                      if (key === 'pin') update.mutate({ id: c.id, patch: { is_pinned: !c.is_pinned } })
                      if (key === 'delete') confirmDelete(c)
                    },
                  }}
                >
                  <button type="button" className="conv-more" aria-label={`Options for ${c.title}`}>
                    <MoreOutlined />
                  </button>
                </Dropdown>
              </div>
            )
          )}
        </section>
      ))}
      {query.hasNextPage && (
        <Button
          type="text"
          size="small"
          block
          loading={query.isFetchingNextPage}
          onClick={() => query.fetchNextPage()}
          className="conv-more-btn"
        >
          Show older conversations
        </Button>
      )}
    </nav>
  )
}
