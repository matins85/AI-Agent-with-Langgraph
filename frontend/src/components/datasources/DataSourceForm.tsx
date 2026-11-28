import { Modal, Form, Input, Select, InputNumber, App } from 'antd'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import type { DataSource } from '@/types'

const TYPES = [
  { value: 'postgres', label: 'PostgreSQL' },
  { value: 'mysql', label: 'MySQL' },
  { value: 'sqlite', label: 'SQLite' },
  { value: 'mssql', label: 'MS SQL Server' },
  { value: 'mongodb', label: 'MongoDB' },
  { value: 'elasticsearch', label: 'Elasticsearch' },
  { value: 'rest_api', label: 'REST API' },
  { value: 'graphql_api', label: 'GraphQL API' },
]

const ACCESS = [
  { value: 'read_only', label: 'Read only' },
  { value: 'read_write', label: 'Read + write' },
  { value: 'full', label: 'Full access' },
]

interface Props {
  open: boolean
  onClose: () => void
  initial?: Partial<DataSource>
}

export function DataSourceForm({ open, onClose, initial }: Props) {
  const qc = useQueryClient()
  const { message } = App.useApp()
  const [form] = Form.useForm()

  const mutation = useMutation({
    mutationFn: async (values: any) => {
      if (initial?.id) return (await api.patch(`/datasources/${initial.id}`, values)).data
      return (await api.post('/datasources/', values)).data
    },
    onSuccess: () => {
      message.success(initial?.id ? 'Data source updated' : 'Data source created')
      qc.invalidateQueries({ queryKey: ['datasources'] })
      form.resetFields()
      onClose()
    },
    onError: (err: any) => {
      message.error(err?.response?.data?.detail ?? 'Failed to save')
    },
  })

  return (
    <Modal
      open={open}
      onCancel={onClose}
      onOk={() => form.submit()}
      title={initial?.id ? 'Edit data source' : 'Add data source'}
      okText={initial?.id ? 'Update' : 'Create'}
      confirmLoading={mutation.isPending}
      width={560}
      destroyOnClose
    >
      <Form
        form={form}
        layout="vertical"
        requiredMark={false}
        initialValues={{
          type: 'postgres',
          access_level: 'read_only',
          is_active: true,
          ...initial,
        }}
        onFinish={(values) => mutation.mutate(values)}
      >
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 14 }}>
          <Form.Item label="Name" name="name" rules={[{ required: true }]}>
            <Input placeholder="production_db" />
          </Form.Item>
          <Form.Item label="Type" name="type">
            <Select options={TYPES} />
          </Form.Item>
        </div>

        <Form.Item label="Description" name="description">
          <Input.TextArea
            rows={2}
            placeholder="What this source holds and when to use it"
          />
        </Form.Item>

        <div style={{ display: 'grid', gridTemplateColumns: '2fr 1fr', gap: 14 }}>
          <Form.Item label="Host" name="host">
            <Input placeholder="db.example.com" />
          </Form.Item>
          <Form.Item label="Port" name="port">
            <InputNumber style={{ width: '100%' }} placeholder="5432" />
          </Form.Item>
        </div>

        <Form.Item label="Database name" name="database_name">
          <Input />
        </Form.Item>

        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 14 }}>
          <Form.Item label="Username" name="username">
            <Input />
          </Form.Item>
          <Form.Item
            label="Password"
            name="password"
            help={initial?.id ? 'Leave blank to keep current value' : undefined}
          >
            <Input.Password />
          </Form.Item>
        </div>

        <Form.Item label="Access level" name="access_level">
          <Select options={ACCESS} />
        </Form.Item>
      </Form>
    </Modal>
  )
}
