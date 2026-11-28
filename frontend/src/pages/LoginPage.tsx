import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Form, Input, Button, App } from 'antd'
import { useAuthStore } from '@/stores/authStore'

export function LoginPage() {
  const [mode, setMode] = useState<'login' | 'register'>('login')
  const navigate = useNavigate()
  const { login, register, isLoading } = useAuthStore()
  const { message } = App.useApp()

  const onFinish = async (values: any) => {
    try {
      if (mode === 'register') {
        await register(values.email, values.username, values.password)
      } else {
        await login(values.email, values.password)
      }
      navigate('/chat')
    } catch (err: any) {
      message.error(err?.response?.data?.detail ?? 'Authentication failed')
    }
  }

  return (
    <div style={{
      height: '100vh',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      background: 'var(--bg-page)',
      padding: 24,
    }}>
      <div style={{
        width: '100%',
        maxWidth: 380,
      }}>
        {/* Wordmark */}
        <div style={{ textAlign: 'center', marginBottom: 32 }}>
          <h1 style={{
            fontFamily: 'var(--font-serif)',
            fontSize: 36,
            fontWeight: 500,
            letterSpacing: '-0.02em',
            margin: 0,
          }}>
            Agent
          </h1>
          <div style={{
            marginTop: 6,
            color: 'var(--text-secondary)',
            fontSize: 14,
          }}>
            {mode === 'login'
              ? 'Sign in to continue to your workspace.'
              : 'Create your workspace.'}
          </div>
        </div>

        <div className="box" style={{ padding: 28 }}>
          <Form layout="vertical" onFinish={onFinish} requiredMark={false}>
            {mode === 'register' && (
              <Form.Item
                label="Username"
                name="username"
                rules={[{ required: true, message: 'Username is required' }]}
              >
                <Input autoFocus />
              </Form.Item>
            )}
            <Form.Item
              label="Email"
              name="email"
              rules={[
                { required: true, message: 'Email is required' },
                { type: 'email', message: 'Enter a valid email' },
              ]}
            >
              <Input autoFocus={mode === 'login'} />
            </Form.Item>
            <Form.Item
              label="Password"
              name="password"
              rules={[{ required: true, message: 'Password is required' }]}
            >
              <Input.Password />
            </Form.Item>
            <Button
              type="primary"
              htmlType="submit"
              loading={isLoading}
              block
              size="large"
              style={{ marginTop: 4 }}
            >
              {mode === 'login' ? 'Sign in' : 'Create account'}
            </Button>
          </Form>

          <div style={{ textAlign: 'center', marginTop: 16, fontSize: 13 }}>
            <button
              onClick={() => setMode(mode === 'login' ? 'register' : 'login')}
              style={{
                background: 'none',
                border: 'none',
                padding: 0,
                color: 'var(--text-secondary)',
                cursor: 'pointer',
              }}
            >
              {mode === 'login'
                ? "No account? Create one"
                : 'Already have an account? Sign in'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
