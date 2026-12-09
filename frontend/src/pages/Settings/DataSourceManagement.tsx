import React, { useEffect, useState } from 'react';
import {
  Table,
  Tag,
  Button,
  Space,
  Modal,
  Form,
  Input,
  Select,
  Switch,
  InputNumber,
  message,
  Badge,
} from 'antd';
import {
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  ReloadOutlined,
  ApiOutlined,
} from '@ant-design/icons';
import { dataSourceApi } from '@/api/services';

const sourceTypeLabels: Record<string, { label: string; color: string }> = {
  es_direct: { label: 'Elasticsearch 直连', color: 'blue' },
  kibana_proxy: { label: 'Kibana Proxy', color: 'purple' },
};

const DataSourceManagement: React.FC = () => {
  const [items, setItems] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editItem, setEditItem] = useState<any | null>(null);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [testingModal, setTestingModal] = useState(false);
  const [healthMap, setHealthMap] = useState<Record<string, { ok: boolean; detail: string }>>({});
  const [form] = Form.useForm();
  const sourceType = Form.useWatch('source_type', form) || 'es_direct';

  const fetchList = async () => {
    setLoading(true);
    try {
      const { data } = await dataSourceApi.list();
      setItems(Array.isArray(data) ? data : []);
    } catch (err) {
      console.error(err);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchList();
  }, []);

  const openCreate = () => {
    setEditItem(null);
    form.resetFields();
    form.setFieldsValue({
      source_type: 'es_direct',
      verify_certs: false,
      request_timeout: 30,
      is_default: false,
    });
    setModalOpen(true);
  };

  const openEdit = (record: any) => {
    setEditItem(record);
    form.resetFields();
    form.setFieldsValue({
      ...record,
      password: '',
    });
    setModalOpen(true);
  };

  const handleSave = async (values: any) => {
    const payload = { ...values };
    if (editItem && !payload.password) {
      delete payload.password;
    }
    try {
      if (editItem) {
        await dataSourceApi.update(editItem.id, payload);
        message.success('数据源已更新');
      } else {
        await dataSourceApi.create(payload);
        message.success('数据源已创建');
      }
      setModalOpen(false);
      setEditItem(null);
      form.resetFields();
      fetchList();
    } catch (err: any) {
      message.error(err.response?.data?.detail || '保存失败');
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await dataSourceApi.remove(id);
      message.success('数据源已删除');
      fetchList();
    } catch (err: any) {
      message.error(err.response?.data?.detail || '删除失败');
    }
  };

  const handleTestSaved = async (id: string) => {
    setTestingId(id);
    try {
      const { data } = await dataSourceApi.testSaved(id);
      if (data?.ok) {
        const extra =
          typeof data.index_patterns === 'number'
            ? `（${data.index_patterns} 个索引模式）`
            : data.cluster_name
              ? `（${data.cluster_name}）`
              : '';
        setHealthMap((prev) => ({ ...prev, [id]: { ok: true, detail: `正常${extra}` } }));
        message.success(`连接成功${extra}`);
      } else {
        setHealthMap((prev) => ({ ...prev, [id]: { ok: false, detail: data?.error || '连接失败' } }));
        message.error(data?.error || '连接失败');
      }
    } catch (err: any) {
      const detail = err.response?.data?.detail || '测试请求失败';
      setHealthMap((prev) => ({ ...prev, [id]: { ok: false, detail } }));
      message.error(detail);
    } finally {
      setTestingId(null);
    }
  };

  const handleTestForm = async () => {
    try {
      const values = await form.validateFields([
        'source_type',
        'hosts',
        'kibana_space',
        'username',
        'password',
        'verify_certs',
        'request_timeout',
      ]);
      setTestingModal(true);
      const { data } = await dataSourceApi.testConfig(values);
      if (data?.ok) {
        const extra =
          typeof data.index_patterns === 'number'
            ? `，发现 ${data.index_patterns} 个索引模式`
            : data.cluster_name
              ? `，集群: ${data.cluster_name}`
              : '';
        message.success(`连通性测试通过${extra}`);
      } else {
        message.error(`连通性测试失败: ${data?.error || '未知错误'}`);
      }
    } catch (err: any) {
      if (err?.errorFields) return;
      message.error(err.response?.data?.detail || '连通性测试失败');
    } finally {
      setTestingModal(false);
    }
  };

  const columns = [
    { title: '名称', dataIndex: 'name', width: 160 },
    {
      title: '类型',
      dataIndex: 'source_type',
      width: 150,
      render: (v: string) => {
        const meta = sourceTypeLabels[v] || { label: v, color: 'default' };
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    { title: '地址', dataIndex: 'hosts', ellipsis: true },
    {
      title: 'Kibana Space',
      dataIndex: 'kibana_space',
      width: 120,
      render: (v: string, r: any) => (r.source_type === 'kibana_proxy' ? v || 'default' : '-'),
    },
    {
      title: '状态',
      width: 150,
      render: (_: any, r: any) => {
        const h = healthMap[r.id];
        if (!h) {
          return <Badge status={r.is_active ? 'processing' : 'default'} text={r.is_active ? '已启用' : '已禁用'} />;
        }
        return h.ok ? (
          <Badge status="success" text={h.detail} />
        ) : (
          <Badge status="error" text="异常" />
        );
      },
    },
    {
      title: '操作',
      width: 190,
      render: (_: any, r: any) => (
        <Space size={4}>
          <Button
            size="small"
            icon={<ApiOutlined />}
            loading={testingId === r.id}
            onClick={() => handleTestSaved(r.id)}
          >
            测试
          </Button>
          <Button size="small" icon={<EditOutlined />} onClick={() => openEdit(r)} />
          <Button
            size="small"
            danger
            icon={<DeleteOutlined />}
            onClick={() =>
              Modal.confirm({
                title: `确认删除数据源「${r.name}」?`,
                content: '若仍有启用的业务线引用此数据源，请先切换业务线数据源后再删除。',
                onOk: () => handleDelete(r.id),
              })
            }
          />
        </Space>
      ),
    },
  ];

  return (
    <>
      <div style={{ marginBottom: 12, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <span style={{ color: 'var(--lm-text-secondary)', fontSize: 13 }}>
          支持配置多个 Elasticsearch 集群或 Kibana Space Proxy 数据源；未指定数据源的业务线默认使用系统主 ES。
        </span>
        <Space>
          <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
            添加数据源
          </Button>
          <Button icon={<ReloadOutlined />} onClick={fetchList} />
        </Space>
      </div>

      <Table
        dataSource={items}
        columns={columns}
        rowKey="id"
        size="small"
        loading={loading}
        pagination={false}
      />

      <Modal
        title={editItem ? '编辑日志数据源' : '添加日志数据源'}
        open={modalOpen}
        onCancel={() => {
          setModalOpen(false);
          setEditItem(null);
        }}
        footer={null}
        width={580}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={handleSave}>
          <Form.Item name="name" label="数据源名称" rules={[{ required: true, message: '请输入名称' }]}>
            <Input placeholder="例如：独立业务 Kibana / 生产 ES 集群 B" />
          </Form.Item>
          <Form.Item name="source_type" label="连接方式" rules={[{ required: true }]}>
            <Select
              options={[
                { value: 'es_direct', label: 'Elasticsearch 直连 (es_direct)' },
                { value: 'kibana_proxy', label: 'Kibana Console Proxy (kibana_proxy)' },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="hosts"
            label={sourceType === 'kibana_proxy' ? 'Kibana Base URL' : 'ES 地址（多个逗号分隔）'}
            rules={[{ required: true, message: '请输入地址' }]}
          >
            <Input
              placeholder={
                sourceType === 'kibana_proxy'
                  ? 'https://kibana.example.com'
                  : 'http://es-node-1:9200,http://es-node-2:9200'
              }
            />
          </Form.Item>
          {sourceType === 'kibana_proxy' && (
            <Form.Item name="kibana_space" label="Kibana Space（留空表示 default 空间）">
              <Input placeholder="例如：my-space（对应 /s/my-space）" />
            </Form.Item>
          )}
          <Space style={{ width: '100%' }} size={16}>
            <Form.Item name="username" label="用户名（可选）" style={{ flex: 1 }}>
              <Input placeholder="Basic Auth 用户名" />
            </Form.Item>
            <Form.Item
              name="password"
              label={editItem ? '密码（留空则保持不变）' : '密码（可选）'}
              style={{ flex: 1 }}
            >
              <Input.Password placeholder="Basic Auth 密码" />
            </Form.Item>
          </Space>
          <Space style={{ width: '100%' }} size={16}>
            <Form.Item name="request_timeout" label="超时（秒）" initialValue={30} style={{ flex: 1 }}>
              <InputNumber min={5} max={120} style={{ width: '100%' }} />
            </Form.Item>
            <Form.Item name="verify_certs" label="校验 TLS 证书" valuePropName="checked" style={{ flex: 1 }}>
              <Switch />
            </Form.Item>
          </Space>
          <Form.Item name="description" label="备注">
            <Input.TextArea rows={2} placeholder="可选说明" />
          </Form.Item>
          <Space style={{ width: '100%', justifyContent: 'flex-end' }}>
            <Button icon={<ApiOutlined />} loading={testingModal} onClick={handleTestForm}>
              测试连通性
            </Button>
            <Button type="primary" htmlType="submit">
              保存
            </Button>
          </Space>
        </Form>
      </Modal>
    </>
  );
};

export default DataSourceManagement;
