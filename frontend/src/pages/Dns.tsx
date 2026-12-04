import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  message,
} from 'antd';
import { CloudUploadOutlined, DownloadOutlined, PlusOutlined, SearchOutlined, SettingOutlined, SyncOutlined } from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import {
  createDnsRecord,
  deleteDnsRecord,
  getCloudflareStatus,
  getDnsBindTargets,
  listDnsRecords,
  pullDnsRecords,
  saveCloudflareToken,
  setDnsBinding,
  syncDnsRecord,
  updateDnsRecord,
  type DnsBindTarget,
  type DnsRecordDto,
} from '../api/dns';
import { listTenants, type TenantOption } from '../api/tenants';

const TYPE_COLOR: Record<DnsRecordDto['type'], string> = {
  A: 'blue',
  AAAA: 'purple',
  CNAME: 'green',
  TXT: 'orange',
};

/** DDNS 同步状态（后端 last_status） */
const DDNS_STATUS_TAG: Record<string, { color: string; text: string }> = {
  synced: { color: 'success', text: '已同步' },
  skipped: { color: 'default', text: '已跳过' },
  failed: { color: 'error', text: '同步失败' },
  disabled: { color: 'warning', text: '未启用' },
};

const TARGET_KIND_TEXT: Record<string, string> = {
  server: '保活实例',
  group: '换班组',
  balance: '均衡组',
};

function formatSyncTime(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString();
}

interface DnsFormValues {
  zone_name: string;
  name: string;
  type: DnsRecordDto['type'];
  content: string;
  ttl: number;
  proxied: boolean;
}

/** DNS 解析页：Cloudflare DNS 记录（真实接口）+ 同步 + Token 配置 */
export default function Dns() {
  const [list, setList] = useState<DnsRecordDto[]>([]);
  const [loading, setLoading] = useState(false);
  const [configured, setConfigured] = useState<boolean | null>(null);
  const [keyword, setKeyword] = useState('');
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<DnsRecordDto | null>(null);
  const [tokenOpen, setTokenOpen] = useState(false);
  const [pullOpen, setPullOpen] = useState(false);
  const [syncing, setSyncing] = useState<number | null>(null);
  const [form] = Form.useForm<DnsFormValues>();
  const [tokenForm] = Form.useForm<{ api_token: string }>();
  const [pullForm] = Form.useForm<{ zone_name: string }>();
  // ---- DDNS 绑定（Batch 4）----
  const [bindOpen, setBindOpen] = useState(false);
  const [bindRecord, setBindRecord] = useState<DnsRecordDto | null>(null);
  const [bindTenants, setBindTenants] = useState<TenantOption[]>([]);
  const [bindTenantId, setBindTenantId] = useState<number | undefined>(undefined);
  const [bindTargets, setBindTargets] = useState<DnsBindTarget[]>([]);
  const [bindTargetsLoading, setBindTargetsLoading] = useState(false);
  const [bindKind, setBindKind] = useState<'server' | 'group' | 'balance'>('server');
  const [bindSelected, setBindSelected] = useState<string | undefined>(undefined);
  const [bindSaving, setBindSaving] = useState(false);

  const fetchAll = useCallback(async () => {
    setLoading(true);
    try {
      const [records, status] = await Promise.all([listDnsRecords(), getCloudflareStatus()]);
      setList(records);
      setConfigured(status.configured);
    } catch {
      setList([]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const filtered = useMemo(
    () =>
      list.filter(
        (r) =>
          !keyword ||
          r.name.includes(keyword) ||
          r.content.includes(keyword) ||
          r.zone_name.includes(keyword),
      ),
    [list, keyword],
  );

  const openModal = (r?: DnsRecordDto) => {
    setEditing(r ?? null);
    form.setFieldsValue(
      r ?? ({ type: 'A', ttl: 300, proxied: false } as DnsFormValues),
    );
    setOpen(true);
  };

  const onFinish = async (values: DnsFormValues) => {
    try {
      const res = editing
        ? await updateDnsRecord(editing.id, values)
        : await createDnsRecord(values);
      message.success(res.note ?? (editing ? 'DNS 记录已更新' : 'DNS 记录已添加'));
      setOpen(false);
      form.resetFields();
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  const doSync = async (id: number) => {
    setSyncing(id);
    try {
      const res = await syncDnsRecord(id);
      message.success(res.note ?? '已同步到 Cloudflare');
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    } finally {
      setSyncing(null);
    }
  };

  const doPull = async (values: { zone_name: string }) => {
    try {
      const res = await pullDnsRecords(values.zone_name.trim());
      message.success(`拉取完成：远端 ${res.pulled} 条，新增 ${res.created} 条，更新 ${res.updated} 条`);
      setPullOpen(false);
      pullForm.resetFields();
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  const doSaveToken = async (values: { api_token: string }) => {
    try {
      await saveCloudflareToken(values.api_token.trim());
      message.success('Token 已保存（加密存储）');
      setTokenOpen(false);
      tokenForm.resetFields();
      setConfigured(true);
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  const remove = async (id: number) => {
    try {
      await deleteDnsRecord(id);
      message.success('记录已删除');
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  // ---- DDNS 绑定（Batch 4/5）：保活实例与换班组，均衡组随 Batch 6 开放 ----
  const loadBindTargets = async (tenantId: number) => {
    setBindTargetsLoading(true);
    try {
      setBindTargets(await getDnsBindTargets(tenantId));
    } catch {
      setBindTargets([]);
    } finally {
      setBindTargetsLoading(false);
    }
  };

  const openBind = async (r: DnsRecordDto) => {
    setBindRecord(r);
    setBindTenantId(r.tenant_id ?? undefined);
    setBindKind(r.target_kind === 'group' ? 'group' : r.target_kind === 'balance' ? 'balance' : 'server');
    setBindSelected(r.target_id || undefined);
    setBindTargets([]);
    setBindOpen(true);
    try {
      const tenants = (await listTenants()).filter((t) => t.provider === 'aliyun');
      setBindTenants(tenants);
    } catch {
      setBindTenants([]);
    }
    if (r.tenant_id) void loadBindTargets(r.tenant_id);
  };

  const onBindTenantChange = (tenantId: number) => {
    setBindTenantId(tenantId);
    setBindSelected(undefined);
    void loadBindTargets(tenantId);
  };

  const doSaveBind = async () => {
    if (!bindRecord) return;
    setBindSaving(true);
    try {
      const res = await setDnsBinding(bindRecord.id, {
        target_kind: bindSelected ? bindKind : '',
        target_id: bindSelected ?? '',
        tenant_id: bindSelected ? bindTenantId ?? null : null,
      });
      message.success(res.note ?? '绑定已保存');
      setBindOpen(false);
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    } finally {
      setBindSaving(false);
    }
  };

  const doClearBind = async () => {
    if (!bindRecord) return;
    setBindSaving(true);
    try {
      const res = await setDnsBinding(bindRecord.id, { target_kind: '', target_id: '', tenant_id: null });
      message.success(res.note ?? '绑定已解除');
      setBindOpen(false);
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    } finally {
      setBindSaving(false);
    }
  };

  const columns: ColumnsType<DnsRecordDto> = [
    { title: '域名', dataIndex: 'name', key: 'name', width: 220, ellipsis: true },
    { title: 'Zone', dataIndex: 'zone_name', key: 'zone_name', width: 160 },
    {
      title: '类型',
      dataIndex: 'type',
      key: 'type',
      width: 90,
      render: (v: DnsRecordDto['type']) => <Tag color={TYPE_COLOR[v] ?? 'default'}>{v}</Tag>,
    },
    { title: '记录值', dataIndex: 'content', key: 'content', ellipsis: true },
    { title: 'TTL', dataIndex: 'ttl', key: 'ttl', width: 90, render: (v: number) => (v === 1 ? '自动' : v) },
    {
      title: 'CDN 代理',
      dataIndex: 'proxied',
      key: 'proxied',
      width: 90,
      render: (v: boolean) => (v ? <Tag color="orange">开启</Tag> : <Tag>关闭</Tag>),
    },
    {
      title: '同步状态',
      key: 'sync',
      width: 110,
      render: (_, r) =>
        r.cf_record_id ? <Tag color="success">已同步</Tag> : <Tag color="default">未同步</Tag>,
    },
    {
      title: '绑定目标',
      key: 'binding',
      width: 200,
      ellipsis: true,
      render: (_, r) => {
        if (!r.target_kind) return <span style={{ color: '#999' }}>未绑定</span>;
        return (
          <span title={r.target_id}>
            <Tag color="blue">{TARGET_KIND_TEXT[r.target_kind] ?? r.target_kind}</Tag>
            {r.target_id}
          </span>
        );
      },
    },
    {
      title: 'DDNS 同步',
      key: 'ddns',
      width: 220,
      render: (_, r) => {
        if (!r.target_kind) return <span style={{ color: '#999' }}>—</span>;
        const tag = DDNS_STATUS_TAG[r.last_status] ?? { color: 'default', text: '未同步' };
        return (
          <div>
            <Tag color={tag.color}>{tag.text}</Tag>
            {r.last_ip && <div style={{ fontSize: 12 }}>{r.last_ip}</div>}
            <div style={{ fontSize: 12, color: '#999' }}>
              {r.last_at ? `上次同步 ${formatSyncTime(r.last_at)}` : '尚未同步'}
            </div>
            {r.last_status === 'failed' && r.last_error && (
              <div style={{ fontSize: 12, color: '#cf1322' }} title={r.last_error}>
                {r.last_error.length > 40 ? `${r.last_error.slice(0, 40)}…` : r.last_error}
              </div>
            )}
          </div>
        );
      },
    },
    {
      title: '操作',
      key: 'action',
      width: 260,
      fixed: 'right',
      render: (_, record) => (
        <Space>
          <Button
            type="link"
            size="small"
            icon={<SyncOutlined />}
            loading={syncing === record.id}
            onClick={() => doSync(record.id)}
          >
            同步
          </Button>
          <Button type="link" size="small" onClick={() => openBind(record)}>
            绑定
          </Button>
          <Button type="link" size="small" onClick={() => openModal(record)}>
            编辑
          </Button>
          <Popconfirm title="确定删除这条 DNS 记录吗？（将同时尝试删除 Cloudflare 远端记录）" onConfirm={() => remove(record.id)}>
            <Button type="link" size="small" danger>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <Card
      title="DNS 解析（Cloudflare）"
      extra={
        <Space wrap>
          <Button icon={<SettingOutlined />} onClick={() => setTokenOpen(true)}>
            Token 配置
            {configured === false && <Tag color="warning" style={{ marginLeft: 4 }}>未配置</Tag>}
            {configured === true && <Tag color="success" style={{ marginLeft: 4 }}>已配置</Tag>}
          </Button>
          <Button icon={<DownloadOutlined />} onClick={() => setPullOpen(true)}>
            从 Cloudflare 拉取
          </Button>
          <Button icon={<CloudUploadOutlined />} onClick={fetchAll}>
            刷新
          </Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
            新建记录
          </Button>
        </Space>
      }
    >
      {configured === false && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="尚未配置 Cloudflare API Token"
          description="记录只能保存在本地，无法同步到 Cloudflare。点击右上角「Token 配置」填写 Token（需要 Zone.DNS 编辑权限）。"
        />
      )}
      <Input
        placeholder="搜索域名 / Zone / 记录值"
        prefix={<SearchOutlined />}
        allowClear
        style={{ width: 280, marginBottom: 16 }}
        value={keyword}
        onChange={(e) => setKeyword(e.target.value)}
      />
      <Table<DnsRecordDto>
        rowKey="id"
        columns={columns}
        dataSource={filtered}
        loading={loading}
        scroll={{ x: 1500 }}
        pagination={{ showSizeChanger: true, showTotal: (t) => `共 ${t} 条记录` }}
      />

      {/* DDNS 绑定 */}
      <Modal
        title={`DDNS 绑定：${bindRecord?.name ?? ''}`}
        open={bindOpen}
        onCancel={() => setBindOpen(false)}
        onOk={doSaveBind}
        confirmLoading={bindSaving}
        destroyOnClose
        footer={[
          <Button key="clear" danger disabled={!bindRecord?.target_kind || bindSaving} onClick={doClearBind}>
            解除绑定
          </Button>,
          <Button key="cancel" onClick={() => setBindOpen(false)}>
            取消
          </Button>,
          <Button key="ok" type="primary" loading={bindSaving} onClick={doSaveBind}>
            保存绑定
          </Button>,
        ]}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message="绑定后对账自动跟随目标"
          description="每 60 秒对账一次：目标在运行且公网 IP 变了，才会同步到 Cloudflare；IP 没变时零请求。目标停机或无公网 IP 时跳过，不动记录。换班组绑定跟随当前当班实例，换班进行中 15 分钟内对账不动记录、由换班结算统一改。均衡组绑定跟随当前在跑成员。"
        />
        <Form layout="vertical">
          <Form.Item label="阿里云租户" required>
            <Select
              placeholder="选择租户"
              value={bindTenantId}
              onChange={onBindTenantChange}
              options={bindTenants.map((t) => ({ label: `${t.name}（${t.region || ''}）`, value: t.id }))}
            />
          </Form.Item>
          <Form.Item label="绑定类型" required>
            <Select
              value={bindKind}
              onChange={(v: 'server' | 'group' | 'balance') => { setBindKind(v); setBindSelected(undefined); }}
              options={[
                { label: '保活实例', value: 'server' },
                { label: '换班组（跟随当前当班实例）', value: 'group' },
                { label: '均衡组（跟随当前在跑成员）', value: 'balance' },
              ]}
            />
          </Form.Item>
          <Form.Item label={bindKind === 'group' ? '换班组' : bindKind === 'balance' ? '均衡组' : '保活实例'} required>
            <Select
              placeholder={bindTenantId ? (bindKind === 'group' ? '选择换班组' : bindKind === 'balance' ? '选择均衡组' : '选择保活实例') : '请先选择租户'}
              value={bindSelected}
              onChange={setBindSelected}
              loading={bindTargetsLoading}
              disabled={!bindTenantId}
              options={bindTargets
                .filter((t) => t.target_kind === bindKind)
                .map((t) => ({
                  label: bindKind === 'group'
                    ? `${t.group_name}（${t.rotation_mode_label ?? ''} · ${t.member_count ?? 0} 台 · 当班 ${t.duty_instance_name ?? '—'}${t.duty_public_ip ? ` · ${t.duty_public_ip}` : ''}）`
                    : bindKind === 'balance'
                      ? `${t.group_name}（每 ${t.eval_period_hours ?? ''} 小时评估 · ${t.member_count ?? 0} 台 · 在跑 ${t.running_instance_name ?? '—'}${t.running_public_ip ? ` · ${t.running_public_ip}` : ''}）`
                      : `${t.instance_name}（${t.status}${t.public_ip ? ` · ${t.public_ip}` : ''}）`,
                  value: t.target_id,
                }))}
            />
          </Form.Item>
        </Form>
      </Modal>

      {/* 新建 / 编辑 */}
      <Modal
        title={editing ? '编辑 DNS 记录' : '新建 DNS 记录'}
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        destroyOnClose
      >
        <Form<DnsFormValues> form={form} layout="vertical" onFinish={onFinish}>
          <Form.Item name="zone_name" label="Zone（根域名）" rules={[{ required: true, message: '请输入 zone' }]} tooltip="如 example.com，需已接入 Cloudflare">
            <Input placeholder="如：example.com" />
          </Form.Item>
          <Form.Item name="name" label="记录名（完整域名）" rules={[{ required: true, message: '请输入记录名' }]}>
            <Input placeholder="如：panel.example.com" />
          </Form.Item>
          <Form.Item name="type" label="记录类型" rules={[{ required: true }]}>
            <Select options={(['A', 'AAAA', 'CNAME', 'TXT'] as const).map((t) => ({ label: t, value: t }))} />
          </Form.Item>
          <Form.Item name="content" label="记录值" rules={[{ required: true, message: '请输入记录值' }]}>
            <Input placeholder="IP 或目标域名" />
          </Form.Item>
          <Space style={{ display: 'flex' }} size={16}>
            <Form.Item name="ttl" label="TTL（秒，1=自动）" rules={[{ required: true }]} style={{ flex: 1 }}>
              <InputNumber min={1} max={86400} style={{ width: '100%' }} />
            </Form.Item>
            <Form.Item name="proxied" label="CDN 代理" valuePropName="checked" style={{ flex: 1 }}>
              <Switch />
            </Form.Item>
          </Space>
        </Form>
      </Modal>

      {/* Token 配置 */}
      <Modal
        title="Cloudflare API Token"
        open={tokenOpen}
        onCancel={() => setTokenOpen(false)}
        onOk={() => tokenForm.submit()}
        destroyOnClose
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message="Token 权限要求"
          description="在 Cloudflare 控制台创建 API Token，模板选择「编辑区域 DNS」或自定义授予 Zone.DNS 编辑权限。Token 加密存储在本地数据库，不会回显。"
        />
        <Form<{ api_token: string }> form={tokenForm} layout="vertical" onFinish={doSaveToken}>
          <Form.Item name="api_token" label="API Token" rules={[{ required: true, message: '请输入 Token' }]}>
            <Input.Password placeholder="粘贴 Cloudflare API Token" autoComplete="off" />
          </Form.Item>
        </Form>
      </Modal>

      {/* 从远端拉取 */}
      <Modal
        title="从 Cloudflare 拉取记录"
        open={pullOpen}
        onCancel={() => setPullOpen(false)}
        onOk={() => pullForm.submit()}
        destroyOnClose
      >
        <Form<{ zone_name: string }> form={pullForm} layout="vertical" onFinish={doPull}>
          <Form.Item name="zone_name" label="Zone（根域名）" rules={[{ required: true, message: '请输入 zone' }]}>
            <Input placeholder="如：example.com" />
          </Form.Item>
        </Form>
      </Modal>
    </Card>
  );
}
