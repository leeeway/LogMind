import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Table, Tag, Button, Space, Typography, Card, Modal, Form, Input, Select, Switch, message, Tooltip, Progress, Alert, Badge, Popconfirm } from 'antd';
import { PlusOutlined, EditOutlined, ReloadOutlined, ClusterOutlined, ApiOutlined, ExperimentOutlined, SearchOutlined, EyeOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { businessLineApi, dataSourceApi } from '@/api/services';

const { Title, Text } = Typography;

const languageLabels: Record<string, string> = {
  auto: '自动识别', java: 'Java', csharp: 'C#', python: 'Python', go: 'Go', other: '通用',
};

const BusinessLineList: React.FC = () => {
  const navigate = useNavigate();
  const [lines, setLines] = useState<any[]>([]);
  const [dataSources, setDataSources] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [editId, setEditId] = useState<string | null>(null);
  const [discovered, setDiscovered] = useState<any[]>([]);
  const [discovering, setDiscovering] = useState(false);
  const [discoverModalOpen, setDiscoverModalOpen] = useState(false);
  const [discoverSearch, setDiscoverSearch] = useState('');
  const [selectedDiscKeys, setSelectedDiscKeys] = useState<React.Key[]>([]);
  const [batchActionLoading, setBatchActionLoading] = useState(false);
  const [form] = Form.useForm();

  const filteredDiscovered = discovered.filter((d: any) => {
    if (!discoverSearch.trim()) return true;
    const q = discoverSearch.toLowerCase();
    return (
      (d.index_name && d.index_name.toLowerCase().includes(q)) ||
      (d.index_pattern && d.index_pattern.toLowerCase().includes(q))
    );
  });

  const handleBatchConfirm = async () => {
    if (selectedDiscKeys.length === 0) return;
    setBatchActionLoading(true);
    try {
      let count = 0;
      for (const key of selectedDiscKeys) {
        await businessLineApi.confirmDiscovered(String(key));
        count++;
      }
      message.success(`已成功添加 ${count} 个服务`);
      setSelectedDiscKeys([]);
      await fetchDiscovered();
      await fetchLines();
    } catch (err: any) {
      message.error('部分服务添加失败');
    } finally {
      setBatchActionLoading(false);
    }
  };

  const handleBatchIgnore = async () => {
    if (selectedDiscKeys.length === 0) return;
    setBatchActionLoading(true);
    try {
      let count = 0;
      for (const key of selectedDiscKeys) {
        await businessLineApi.ignoreDiscovered(String(key));
        count++;
      }
      message.success(`已忽略 ${count} 个服务`);
      setSelectedDiscKeys([]);
      await fetchDiscovered();
    } catch (err: any) {
      message.error('操作失败');
    } finally {
      setBatchActionLoading(false);
    }
  };

  const fetchLines = async () => {
    setLoading(true);
    try {
      const { data } = await businessLineApi.list({ page_size: 100 });
      setLines(data?.items || []);
    } catch (err) { console.error(err); }
    finally { setLoading(false); }
  };

  const fetchDiscovered = async () => {
    try {
      const { data } = await businessLineApi.listDiscovered();
      setDiscovered((data?.items || []).filter((d: any) => d.status === 'pending'));
    } catch (err) { console.error(err); }
  };

  const fetchDataSources = async () => {
    try {
      const { data } = await dataSourceApi.list();
      setDataSources(Array.isArray(data) ? data : []);
    } catch (err) { console.error(err); }
  };

  useEffect(() => { 
    fetchLines(); 
    fetchDiscovered();
    fetchDataSources();
  }, []);

  const handleDiscover = async () => {
    setDiscovering(true);
    try {
      await businessLineApi.discover();
      message.success('扫描完成');
      await fetchDiscovered();
    } catch (err: any) { message.error(err.response?.data?.detail || '扫描失败'); }
    finally { setDiscovering(false); }
  };

  const handleConfirm = async (id: string) => {
    try {
      await businessLineApi.confirmDiscovered(id);
      message.success('已添加为监控服务');
      fetchDiscovered();
      fetchLines();
    } catch (err: any) { message.error(err.response?.data?.detail || '确认失败'); }
  };

  const handleIgnore = async (id: string) => {
    try {
      await businessLineApi.ignoreDiscovered(id);
      message.success('已忽略');
      fetchDiscovered();
    } catch (err: any) { message.error(err.response?.data?.detail || '操作失败'); }
  };

  const handleConfirmAll = async () => {
    try {
      await businessLineApi.confirmAllDiscovered();
      message.success(`已添加 ${discovered.length} 个服务`);
      fetchDiscovered();
      fetchLines();
    } catch (err: any) { message.error(err.response?.data?.detail || '批量确认失败'); }
  };

  const handleSave = async (values: any) => {
    try {
      if (editId) {
        await businessLineApi.update(editId, values);
        message.success('服务已更新');
      } else {
        await businessLineApi.create(values);
        message.success('服务已创建');
      }
      setFormOpen(false);
      form.resetFields();
      setEditId(null);
      fetchLines();
    } catch (err: any) { message.error(err.response?.data?.detail || '保存失败'); }
  };

  const toggleAI = async (record: any) => {
    try {
      await businessLineApi.update(record.id, { ai_enabled: !record.ai_enabled });
      message.success(record.ai_enabled ? 'AI 分析已关闭' : 'AI 分析已开启');
      fetchLines();
    } catch { message.error('操作失败'); }
  };

  const openEdit = (record: any) => {
    setEditId(record.id);
    form.setFieldsValue(record);
    setFormOpen(true);
  };

  const columns = [
    {
      title: '服务名称', dataIndex: 'name', width: 160,
      render: (name: string, r: any) => (
        <Space>
          <span style={{ width: 8, height: 8, borderRadius: '50%', background: r.is_active ? '#52c41a' : '#8c8c8c', display: 'inline-block' }} />
          <a onClick={() => navigate(`/business-lines/${r.id}`)} style={{ color: 'var(--lm-text)', fontWeight: 600 }}>{name}</a>
        </Space>
      ),
    },
    {
      title: '语言', dataIndex: 'language', width: 80,
      render: (v: string) => <Tag style={{ borderRadius: 4 }}>{languageLabels[v] || v}</Tag>,
    },
    {
      title: 'ES 索引', dataIndex: 'es_index_pattern', width: 180, ellipsis: true,
      render: (v: string) => <code style={{ fontSize: 12, color: 'var(--lm-text-tertiary)' }}>{v}</code>,
    },
    {
      title: '权重', dataIndex: 'business_weight', width: 80,
      render: (v: number, r: any) => (
        <Space size={4}>
          <span style={{ fontWeight: 600, color: v >= 8 ? '#ff4d4f' : v >= 5 ? '#faad14' : 'var(--lm-text-tertiary)' }}>{v}</span>
          {r.is_core_path && <Tag color="#ff4d4f" style={{ borderRadius: 4, fontSize: 10 }}>核心</Tag>}
        </Space>
      ),
    },
    {
      title: 'DAU', dataIndex: 'estimated_dau', width: 90,
      render: (v: number) => v ? v.toLocaleString() : '-',
    },
    {
      title: '夜间策略', dataIndex: 'night_policy', width: 100,
      render: (v: string) => {
        const map: Record<string, { label: string; color: string }> = {
          always: { label: '始终通知', color: '#ff4d4f' },
          p0_only: { label: 'P0 通知', color: '#fa8c16' },
          silent: { label: '静默', color: '#52c41a' },
        };
        const m = map[v] || { label: v, color: '#8c8c8c' };
        return <Tag color={m.color} style={{ borderRadius: 4, fontSize: 11 }}>{m.label}</Tag>;
      },
    },
    {
      title: '通知级别', dataIndex: 'min_notify_priority', width: 110,
      render: (v: string) => {
        const map: Record<string, { label: string; color: string }> = {
          default: { label: '跟随全局', color: 'default' },
          P0: { label: '仅 P0', color: 'red' },
          P1: { label: 'P0 + P1', color: 'orange' },
          P2: { label: '全部通知', color: 'green' },
        };
        const m = map[v] || { label: '跟随全局', color: 'default' };
        return <Tag color={m.color} style={{ borderRadius: 4, fontSize: 11 }}>{m.label}</Tag>;
      },
    },
    {
      title: 'AI', dataIndex: 'ai_enabled', width: 60,
      render: (v: boolean, r: any) => (
        <Tooltip title={v ? '关闭 AI 分析' : '开启 AI 分析'}>
          <Switch size="small" checked={v} onChange={() => toggleAI(r)} />
        </Tooltip>
      ),
    },
    {
      title: '操作', width: 60,
      render: (_: any, r: any) => (
        <Button size="small" icon={<EditOutlined />} onClick={() => openEdit(r)} />
      ),
    },
  ];

  const discoveredColumns = [
    {
      title: '服务名称',
      dataIndex: 'index_name',
      width: 220,
      render: (name: string) => (
        <span style={{ fontWeight: 600, color: 'var(--lm-text)' }}>{name}</span>
      ),
    },
    {
      title: 'ES 索引模式',
      dataIndex: 'index_pattern',
      render: (pattern: string) => (
        <code style={{ fontSize: 12, color: 'var(--lm-text-tertiary)' }}>{pattern}</code>
      ),
    },
    {
      title: '操作',
      width: 140,
      render: (_: any, r: any) => (
        <Space size={6}>
          <Button size="small" type="primary" onClick={() => handleConfirm(r.id)}>添加</Button>
          <Button size="small" onClick={() => handleIgnore(r.id)}>忽略</Button>
        </Space>
      ),
    },
  ];

  return (
    <div className="lm-animate-in">
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 20 }}>
        <Space>
          <Title level={4} style={{ margin: 0, color: 'var(--lm-text)' }}>
            <ClusterOutlined style={{ marginRight: 8 }} />服务管理
          </Title>
          <Tag color="blue">{lines.length} 个服务</Tag>
          <Tag color={lines.filter(l => l.ai_enabled).length > 0 ? '#52c41a' : '#8c8c8c'}>
            <ExperimentOutlined /> {lines.filter(l => l.ai_enabled).length} AI 启用
          </Tag>
        </Space>
        <Space>
          <Button icon={<SearchOutlined />} loading={discovering} onClick={handleDiscover}>扫描发现</Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => { setEditId(null); form.resetFields(); setFormOpen(true); }}>添加服务</Button>
          <Button icon={<ReloadOutlined />} onClick={fetchLines} />
        </Space>
      </div>

      {discovered.length > 0 && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16, borderRadius: 12, background: 'rgba(22, 119, 255, 0.06)', border: '1px solid rgba(22, 119, 255, 0.2)' }}
          message={
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <Space>
                <span>🆕 扫描发现 <strong>{discovered.length}</strong> 个新的生产服务待接入</span>
              </Space>
              <Space size={8}>
                <Button size="small" type="primary" icon={<EyeOutlined />} onClick={() => setDiscoverModalOpen(true)}>
                  查看并接入 ({discovered.length})
                </Button>
                <Popconfirm
                  title={`确定要将全部 ${discovered.length} 个新发现的服务一键添加为监控吗？`}
                  onConfirm={handleConfirmAll}
                  okText="确定"
                  cancelText="取消"
                >
                  <Button size="small" icon={<ThunderboltOutlined />}>一键全部添加</Button>
                </Popconfirm>
              </Space>
            </div>
          }
        />
      )}

      <Card style={{ background: 'var(--lm-bg-card)', border: '1px solid var(--lm-border-light)', borderRadius: 12 }} styles={{ body: { padding: 0 } }}>
        <Table dataSource={lines} columns={columns} rowKey="id" size="small" loading={loading} pagination={false} />
      </Card>

      {/* Form Modal */}
      <Modal title={editId ? '编辑服务' : '添加服务'} open={formOpen} onCancel={() => { setFormOpen(false); setEditId(null); }} footer={null} width={600} destroyOnClose>
        <Form form={form} layout="vertical" onFinish={handleSave}>
          <Form.Item name="name" label="服务名称" rules={[{ required: true }]}><Input /></Form.Item>
          <Form.Item name="es_index_pattern" label="ES 索引模式" rules={[{ required: true }]}><Input placeholder="e.g. prod-webserver-*" /></Form.Item>
          <Form.Item name="data_source_id" label="日志数据源">
            <Select
              allowClear
              placeholder="默认主 ES 集群"
              options={dataSources.map((ds: any) => ({
                value: ds.id,
                label: `${ds.name} (${ds.source_type === 'kibana_proxy' ? 'Kibana Proxy' : 'ES'})`,
              }))}
            />
          </Form.Item>
          <Form.Item name="description" label="描述"><Input.TextArea rows={2} /></Form.Item>
          <Space style={{ width: '100%' }} size={16}>
            <Form.Item name="language" label="语言" initialValue="java" style={{ flex: 1 }}>
              <Select options={Object.entries(languageLabels).map(([k, v]) => ({ value: k, label: v }))} />
            </Form.Item>
            <Form.Item name="severity_threshold" label="日志级别" initialValue="error" style={{ flex: 1 }}>
              <Select options={[
                { value: 'error', label: 'Error' },
                { value: 'warning', label: 'Warning' },
                { value: 'critical', label: 'Critical' },
              ]} />
            </Form.Item>
          </Space>
          <Space style={{ width: '100%' }} size={16}>
            <Form.Item name="business_weight" label="权重 (1-10)" initialValue={5} style={{ flex: 1 }}>
              <Select options={[1,2,3,4,5,6,7,8,9,10].map(n => ({ value: n, label: `${n}` }))} />
            </Form.Item>
            <Form.Item name="estimated_dau" label="预估 DAU" initialValue={0} style={{ flex: 1 }}>
              <Input type="number" />
            </Form.Item>
          </Space>
          <Space style={{ width: '100%' }} size={16}>
            <Form.Item name="night_policy" label="夜间策略" initialValue="p0_only" style={{ flex: 1 }}>
              <Select options={[
                { value: 'always', label: '始终通知' },
                { value: 'p0_only', label: '仅 P0 通知' },
                { value: 'silent', label: '完全静默' },
              ]} />
            </Form.Item>
            <Form.Item name="min_notify_priority" label="通知级别" initialValue="default" style={{ flex: 1 }}>
              <Select options={[
                { value: 'default', label: '跟随全局' },
                { value: 'P0', label: '仅 P0 (严重)' },
                { value: 'P1', label: 'P0 + P1 (警告)' },
                { value: 'P2', label: '全部通知' },
              ]} />
            </Form.Item>
          </Space>
          <Space style={{ width: '100%' }} size={16}>
            <Form.Item name="webhook_url" label="Webhook URL" style={{ flex: 3 }}><Input placeholder="可选 - WeChat/DingTalk/Feishu Webhook" /></Form.Item>
            <Form.Item name="is_core_path" label="核心路径" valuePropName="checked" initialValue={false} style={{ flex: 1, marginTop: 30 }}>
              <Switch />
            </Form.Item>
          </Space>
          <Form.Item><Button type="primary" htmlType="submit" block>保存</Button></Form.Item>
        </Form>
      </Modal>

      {/* Discovered Services Approval Modal */}
      <Modal
        title={
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', paddingRight: 32 }}>
            <Space>
              <SearchOutlined style={{ color: '#1677ff' }} />
              <span>待确认的生产服务</span>
              <Tag color="processing">{discovered.length} 个待接入</Tag>
            </Space>
          </div>
        }
        open={discoverModalOpen}
        onCancel={() => { setDiscoverModalOpen(false); setSelectedDiscKeys([]); }}
        footer={null}
        width={860}
        destroyOnClose
      >
        <div style={{ marginBottom: 14, display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
          <Input.Search
            placeholder="搜索服务名称或 ES 索引模式..."
            allowClear
            value={discoverSearch}
            onChange={(e) => setDiscoverSearch(e.target.value)}
            style={{ width: 280 }}
          />
          <Space>
            {selectedDiscKeys.length > 0 && (
              <>
                <Button
                  size="small"
                  type="primary"
                  loading={batchActionLoading}
                  onClick={handleBatchConfirm}
                >
                  批量添加 ({selectedDiscKeys.length})
                </Button>
                <Button
                  size="small"
                  loading={batchActionLoading}
                  onClick={handleBatchIgnore}
                >
                  批量忽略 ({selectedDiscKeys.length})
                </Button>
              </>
            )}
            <Popconfirm
              title={`确定要将所有 ${discovered.length} 个服务一键全部添加为监控吗？`}
              onConfirm={async () => {
                await handleConfirmAll();
                setDiscoverModalOpen(false);
              }}
              okText="确定"
              cancelText="取消"
            >
              <Button size="small" type="dashed" icon={<ThunderboltOutlined />}>
                一键全部添加 ({discovered.length})
              </Button>
            </Popconfirm>
          </Space>
        </div>

        <Table
          dataSource={filteredDiscovered}
          columns={discoveredColumns}
          rowKey="id"
          size="small"
          rowSelection={{
            selectedRowKeys: selectedDiscKeys,
            onChange: (keys) => setSelectedDiscKeys(keys),
          }}
          pagination={{
            pageSize: 10,
            showSizeChanger: true,
            pageSizeOptions: ['10', '20', '50', '100'],
            showTotal: (total) => `共 ${total} 个待接入服务`,
          }}
          scroll={{ y: 420 }}
        />
      </Modal>
    </div>
  );
};

export default BusinessLineList;
