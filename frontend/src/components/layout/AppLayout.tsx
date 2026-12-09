import { Outlet, useNavigate, useLocation } from 'react-router-dom'
import { Layout, Menu, Button } from 'antd'
import {
  MessageOutlined,
  DatabaseOutlined,
  ThunderboltOutlined,
  FileTextOutlined,
  SettingOutlined,
  LogoutOutlined,
  PlusOutlined,
} from '@ant-design/icons'
import { useAuthStore } from '@/stores/authStore'
import { ConversationList } from './ConversationList'

const { Sider, Content } = Layout

const items = [
  { key: '/chat', icon: <MessageOutlined />, label: 'Chat' },
  { key: '/datasources', icon: <DatabaseOutlined />, label: 'Data sources' },
  { key: '/models', icon: <ThunderboltOutlined />, label: 'Models' },
  { key: '/documents', icon: <FileTextOutlined />, label: 'Documents' },
  { key: '/settings', icon: <SettingOutlined />, label: 'Settings' },
]

export function AppLayout() {
  const navigate = useNavigate()
  const location = useLocation()
  const logout = useAuthStore((s) => s.logout)

  const selected = items.find((i) => location.pathname.startsWith(i.key))?.key ?? '/chat'

  return (
    <Layout style={{ height: '100vh', background: 'var(--bg-page)' }}>
      <Sider
        width={260}
        theme="light"
        style={{
          background: 'var(--bg-page)',
          borderRight: '1px solid var(--border-hair)',
          padding: 0,
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
          {/* Wordmark — the only serif on the page, framing the agent's voice */}
          <div style={{
            padding: '20px 20px 16px',
            borderBottom: '1px solid var(--border-hair)',
          }}>
            <div style={{
              fontFamily: 'var(--font-serif)',
              fontSize: 22,
              fontWeight: 500,
              letterSpacing: '-0.02em',
              lineHeight: 1,
            }}>
              Agent
            </div>
            <div style={{
              marginTop: 4,
              fontSize: 12,
              color: 'var(--text-tertiary)',
              letterSpacing: '0.01em',
            }}>
              LangGraph · Ollama
            </div>
          </div>

          <div style={{ padding: '12px 12px 4px' }}>
            <Button
              icon={<PlusOutlined />}
              onClick={() => navigate('/chat')}
              style={{ width: '100%', justifyContent: 'flex-start' }}
            >
              New chat
            </Button>
          </div>

          <Menu
            mode="inline"
            selectedKeys={[selected]}
            onClick={({ key }) => navigate(key)}
            items={items}
            style={{
              border: 'none',
              background: 'transparent',
              padding: '0 8px 8px',
              flex: 'none',
            }}
          />

          <div style={{
            flex: 1,
            minHeight: 0,
            overflowY: 'auto',
            borderTop: '1px solid var(--border-hair)',
            padding: '4px 8px 12px',
          }}>
            <ConversationList />
          </div>

          <div style={{
            borderTop: '1px solid var(--border-hair)',
            padding: 12,
          }}>
            <Button
              type="text"
              icon={<LogoutOutlined />}
              onClick={() => { logout(); navigate('/login') }}
              style={{ width: '100%', justifyContent: 'flex-start', color: 'var(--text-secondary)' }}
            >
              Log out
            </Button>
          </div>
        </div>
      </Sider>

      <Layout style={{ background: 'var(--bg-page)' }}>
        <Content style={{ overflow: 'hidden', display: 'flex', flexDirection: 'column' }}>
          <Outlet />
        </Content>
      </Layout>
    </Layout>
  )
}
