import { useCallback, useEffect, useState } from 'react';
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
  Typography,
  message,
} from 'antd';
import { BellOutlined, PlusOutlined, SendOutlined } from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import {
  createNotification,
  deleteNotification,
  getNotifyEventSettings,
  updateNotifyEventSettings,
  type NotifyEventCategory,
  type NotifyEventSettings,
  listNotifications,
  testNotification,
  updateNotification,
  type NotificationChannel,
  type NotificationType,
  type TestSendResult,
} from '../api/notifications';
import { getTgBotConfig, updateTgBotConfig } from '../api/system';

const { Text } = Typography;

const TYPE_META: Record<NotificationType, { color: string; text: string }> = {
  telegram: { color: 'blue', text: 'Telegram' },
  email: { color: 'orange', text: '邮件' },
  webhook: { color: 'purple', text: 'Webhook' },
};

const EVENT_LABELS: { key: NotifyEventCategory; label: string }[] = [
  { key: 'shift', label: '换班完成（含手动换班）' },
  { key: 'failover', label: '故障转移' },
  { key: 'balance', label: '均衡切换完成（含手动均衡）' },
  { key: 'balance_error', label: '均衡异常 / 耗尽' },
  { key: 'recovery', label: '抢占 / 保活拉起恢复' },
  { key: 'breaker', label: '全局熔断' },
  { key: 'limit_stop', label: '超限停机' },
  { key: 'keepalive', label: '保活相关' },
  { key: 'error', label: '其他 CDT 异常' },
];

interface ChannelFormValues {
  name: string;
  type: NotificationType;
  enabled: boolean;
  bot_token?: string;
  chat_id?: string;
  smtp_host?: string;
  smtp_port?: number;
  smtp_user?: string;
  smtp_pass?: string;
  from_addr?: string;
  to_addrs?: string;
  webhook_url?: string;
  webhook_secret?: string;
}

/** 测试发送结果弹窗 */
function TestResultModal({ result, open, onClose }: { result: TestSendResult | null; open: boolean; onClose: () => void }) {
  return (
    <Modal title="测试发送结果" open={open} onCancel={onClose} footer={<Button onClick={onClose}>关闭</Button>}>
      {result && (
        <Space direction="vertical" style={{ width: '100%' }}>
          <div>
            发送{result.ok ? '成功' : '失败'}
            {result.name ? `（${result.name}）` : ''}
          </div>
          <div style={{ color: result.ok ? '#52c41a' : '#ff4d4f', wordBreak: 'break-all' }}>{result.msg}</div>
        </Space>
      )}
    </Modal>
  );
}

/** 通知渠道配置页：Telegram / 邮件渠道的 CRUD + 测试发送 */
export default function Notifications() {
  const [list, setList] = useState<NotificationChannel[]>([]);
  const [loading, setLoading] = useState(false);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<NotificationChannel | null>(null);
  const [testLoadingId, setTestLoadingId] = useState<number | null>(null);
  const [testResult, setTestResult] = useState<TestSendResult | null>(null);
  const [testResultOpen, setTestResultOpen] = useState(false);
  const [form] = Form.useForm<ChannelFormValues>();
  const channelType = Form.useWatch('type', form);
  // TG 机器人操作
  const [botEnabled, setBotEnabled] = useState(false);
  const [botChatIds, setBotChatIds] = useState('');
  const [botHasToken, setBotHasToken] = useState(false);
  const [botSaving, setBotSaving] = useState(false);
  // AI 聊天配置（SiliconFlow）
  const [aiApiKey, setAiApiKey] = useState('');
  const [aiHasKey, setAiHasKey] = useState(false);
  const [aiBaseUrl, setAiBaseUrl] = useState('https://api.siliconflow.cn/v1');
  const [aiModel, setAiModel] = useState('Qwen/Qwen3-8B');
  // CDT 通知事件开关（默认全开，切换即保存）
  const [eventSettings, setEventSettings] = useState<NotifyEventSettings | null>(null);
  const [eventSavingKey, setEventSavingKey] = useState<NotifyEventCategory | null>(null);
  const [eventError, setEventError] = useState('');

  const fetchBot = useCallback(async () => {
    try {
      const cfg = await getTgBotConfig();
      setBotEnabled(cfg.enabled);
      setBotChatIds((cfg.chat_ids ?? []).join(','));
      setBotHasToken(!!cfg.token);
      setAiHasKey(!!cfg.ai_has_key);
      if (cfg.ai_base_url) setAiBaseUrl(cfg.ai_base_url);
      if (cfg.ai_model) setAiModel(cfg.ai_model);
    } catch {
      /* 无管理员权限时接口 403，静默 */
    }
  }, []);

  const saveBot = async () => {
    setBotSaving(true);
    try {
      await updateTgBotConfig(botEnabled, botChatIds, {
        api_key: aiApiKey.trim(),
        base_url: aiBaseUrl.trim(),
        model: aiModel,
      });
      setAiApiKey('');
      message.success('TG 机器人配置已保存');
      fetchBot();
    } finally {
      setBotSaving(false);
    }
  };

  const fetchAll = useCallback(async () => {
    setLoading(true);
    try {
      setList(await listNotifications());
    } catch {
      setList([]);
    } finally {
      setLoading(false);
    }
  }, []);

  const fetchEventSettings = useCallback(async () => {
    try {
      setEventSettings(await getNotifyEventSettings());
    } catch {
      setEventSettings(null);
    }
  }, []);

  const toggleEvent = async (key: NotifyEventCategory, checked: boolean) => {
    if (!eventSettings) return;
    const prev = eventSettings;
    setEventSettings({ ...prev, [key]: checked });
    setEventSavingKey(key);
    setEventError('');
    try {
      setEventSettings(await updateNotifyEventSettings({ [key]: checked }));
    } catch {
      setEventSettings(prev);
      setEventError('保存失败，开关已恢复为原状态，请重试。');
    } finally {
      setEventSavingKey(null);
    }
  };

  useEffect(() => {
    fetchAll();
    fetchBot();
    fetchEventSettings();
  }, [fetchAll, fetchBot, fetchEventSettings]);

  const openCreate = () => {
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({ type: 'telegram', enabled: true, smtp_port: 587 });
    setOpen(true);
  };

  const openEdit = (record: NotificationChannel) => {
    setEditing(record);
    form.resetFields();
    // 敏感字段留空表示不改（后端浅合并）
    const cfg = record.config ?? {};
    form.setFieldsValue({
      name: record.name,
      type: record.type,
      enabled: record.enabled,
      bot_token: '',
      chat_id: cfg.chat_id ?? '',
      smtp_host: cfg.smtp_host ?? '',
      smtp_port: cfg.smtp_port ? Number(cfg.smtp_port) : 587,
      smtp_user: cfg.smtp_user ?? '',
      smtp_pass: '',
      from_addr: cfg.from_addr ?? '',
      to_addrs: Array.isArray(cfg.to_addrs) ? (cfg.to_addrs as string[]).join('\n') : (cfg.to_addrs ?? ''),
      webhook_url: cfg.webhook_url ?? '',
      webhook_secret: '',
    });
    setOpen(true);
  };

  /** 表单值 → 后端 config_json；编辑时敏感字段留空则不传 */
  const buildConfigJson = (values: ChannelFormValues): Record<string, unknown> => {
    if (values.type === 'telegram') {
      const cfg: Record<string, unknown> = { chat_id: values.chat_id?.trim() };
      if (values.bot_token?.trim()) cfg.bot_token = values.bot_token.trim();
      return cfg;
    }
    if (values.type === 'webhook') {
      const cfg: Record<string, unknown> = { webhook_url: values.webhook_url?.trim() };
      if (values.webhook_secret?.trim()) cfg.webhook_secret = values.webhook_secret.trim();
      return cfg;
    }
    const addrs = (values.to_addrs ?? '').split('\n').map((s) => s.trim()).filter(Boolean);
    const cfg: Record<string, unknown> = {
      smtp_host: values.smtp_host?.trim(),
      smtp_port: values.smtp_port ?? 587,
      smtp_user: values.smtp_user?.trim(),
      to_addrs: addrs,
    };
    if (values.from_addr?.trim()) cfg.from_addr = values.from_addr.trim();
    if (values.smtp_pass?.trim()) cfg.smtp_pass = values.smtp_pass.trim();
    return cfg;
  };

  const onFinish = async (values: ChannelFormValues) => {
    try {
      if (editing) {
        await updateNotification(editing.id, {
          name: values.name,
          enabled: values.enabled,
          config_json: buildConfigJson(values),
        });
        message.success('渠道已更新');
      } else {
        await createNotification({
          type: values.type,
          name: values.name,
          enabled: values.enabled,
          config_json: buildConfigJson(values),
        });
        message.success('渠道已创建');
      }
      setOpen(false);
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  const toggleEnabled = async (record: NotificationChannel, enabled: boolean) => {
    try {
      await updateNotification(record.id, { enabled });
      message.success(enabled ? '渠道已启用' : '渠道已停用');
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  const doTest = async (record: NotificationChannel) => {
    setTestLoadingId(record.id);
    try {
      const result = await testNotification(record.id);
      setTestResult(result);
      setTestResultOpen(true);
      if (result.ok) message.success('测试消息发送成功');
      else message.error('测试消息发送失败');
    } catch {
      /* 错误已由拦截器提示 */
    } finally {
      setTestLoadingId(null);
    }
  };

  const doDelete = async (record: NotificationChannel) => {
    try {
      await deleteNotification(record.id);
      message.success('渠道已删除');
      fetchAll();
    } catch {
      /* 错误已由拦截器提示 */
    }
  };

  const formType = channelType ?? editing?.type ?? 'telegram';
  const isTelegram = formType === 'telegram';
  const isWebhook = formType === 'webhook';

  const columns: ColumnsType<NotificationChannel> = [
    { title: '名称', dataIndex: 'name', key: 'name', width: 180, render: (v: string) => v || '-' },
    {
      title: '类型',
      dataIndex: 'type',
      key: 'type',
      width: 110,
      render: (v: NotificationType) => <Tag color={TYPE_META[v]?.color}>{TYPE_META[v]?.text ?? v}</Tag>,
    },
    {
      title: '关键配置',
      key: 'config',
      ellipsis: true,
      render: (_, r) => {
        const cfg = r.config ?? {};
        if (r.type === 'telegram') return <span>chat_id: {cfg.chat_id ?? '-'}</span>;
        if (r.type === 'webhook') return <span>{cfg.webhook_url ?? '-'}</span>;
        return (
          <span>
            {cfg.smtp_host ?? '-'}:{cfg.smtp_port ?? '-'} →{' '}
            {Array.isArray(cfg.to_addrs) ? (cfg.to_addrs as string[]).join(', ') : (cfg.to_addrs ?? '-')}
          </span>
        );
      },
    },
    {
      title: '启用',
      dataIndex: 'enabled',
      key: 'enabled',
      width: 90,
      render: (v: boolean, r) => <Switch checked={v} onChange={(checked) => toggleEnabled(r, checked)} />,
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 170,
      render: (v: string | null) => (v ? new Date(v).toLocaleString('zh-CN', { hour12: false }) : '-'),
    },
    {
      title: '操作',
      key: 'action',
      width: 240,
      render: (_, record) => (
        <Space>
          <Button
            type="link"
            size="small"
            icon={<SendOutlined />}
            loading={testLoadingId === record.id}
            onClick={() => doTest(record)}
          >
            测试发送
          </Button>
          <Button type="link" size="small" onClick={() => openEdit(record)}>
            编辑
          </Button>
          <Popconfirm title="确定删除该渠道吗？" onConfirm={() => doDelete(record)}>
            <Button type="link" size="small" danger>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div>
      <Card title="TG 机器人操作" style={{ marginBottom: 16 }}>
        <Space direction="vertical" style={{ width: '100%' }} size="middle">
          <Text type="secondary" style={{ fontSize: 12 }}>
            启用后，可在 Telegram 里直接给机器人发命令查实例、管抢机、换 IP。
            Token 复用下方第一个启用的 Telegram 渠道{botHasToken ? '（已配置）' : '（尚未配置 Telegram 渠道）'}。
            支持命令：/start 打开菜单、/instances /instance /snatch /traffic /startvm /stopvm /rebootvm /changeip /ssh。
          </Text>
          <Space wrap>
            <Space>
              <Text>启用机器人操作</Text>
              <Switch checked={botEnabled} onChange={setBotEnabled} />
            </Space>
            <Input
              placeholder="白名单 chat_id，逗号分隔；留空则响应所有人"
              value={botChatIds}
              onChange={(e) => setBotChatIds(e.target.value)}
              style={{ width: 320 }}
            />
            <Button type="primary" loading={botSaving} onClick={saveBot}>
              保存
            </Button>
          </Space>
          <Space wrap align="start">
            <Text type="secondary" style={{ fontSize: 12, paddingTop: 5 }}>AI 聊天：</Text>
            <Input.Password
              placeholder={aiHasKey ? 'API Key 已保存，留空不改' : 'SiliconFlow API Key（未填则 AI 聊天不可用）'}
              value={aiApiKey}
              onChange={(e) => setAiApiKey(e.target.value)}
              autoComplete="new-password"
              style={{ width: 280 }}
            />
            <Input
              placeholder="API 地址"
              value={aiBaseUrl}
              onChange={(e) => setAiBaseUrl(e.target.value)}
              style={{ width: 240 }}
            />
            <Select
              value={aiModel}
              onChange={setAiModel}
              style={{ width: 220 }}
              options={[
                { label: 'DeepSeek-R1 推理', value: 'deepseek-ai/DeepSeek-R1-0528-Qwen3-8B' },
                { label: 'Qwen3-8B', value: 'Qwen/Qwen3-8B' },
                { label: 'GLM-Z1-9B 推理', value: 'THUDM/GLM-Z1-9B-0414' },
                { label: 'Qwen2.5-7B', value: 'Qwen/Qwen2.5-7B-Instruct' },
              ]}
            />
          </Space>
        </Space>
      </Card>
      <Card title="CDT 通知开关" style={{ marginBottom: 16 }}>
        <Space direction="vertical" style={{ width: '100%' }} size="middle">
          <Text type="secondary" style={{ fontSize: 12 }}>
            按事件类型控制 CDT 通知是否发送，切换即保存、立即生效；关闭后该类通知不再发送到任何渠道（Telegram / 邮件 / Webhook 一致）。
            抢机、巡检、每日报告与测试通知不受影响，照常发送。
          </Text>
          {eventError && <Alert type="error" showIcon message={eventError} />}
          {eventSettings ? (
            <Space wrap size={[32, 12]}>
              {EVENT_LABELS.map(({ key, label }) => (
                <Space key={key}>
                  <Text>{label}</Text>
                  <Switch
                    checked={eventSettings[key]}
                    loading={eventSavingKey === key}
                    onChange={(checked) => toggleEvent(key, checked)}
                  />
                </Space>
              ))}
            </Space>
          ) : (
            <Text type="secondary">开关加载中…</Text>
          )}
        </Space>
      </Card>
      <Card
      title={
        <Space>
          <BellOutlined />
          通知渠道
        </Space>
      }
      extra={
        <Space>
          <Button onClick={fetchAll}>刷新</Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
            新建渠道
          </Button>
        </Space>
      }
    >
      <Table<NotificationChannel>
        rowKey="id"
        columns={columns}
        dataSource={list}
        loading={loading}
        scroll={{ x: 1000 }}
        pagination={{ showSizeChanger: true, showTotal: (t) => `共 ${t} 个渠道` }}
      />
      <Modal
        title={editing ? '编辑通知渠道' : '新建通知渠道'}
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        destroyOnClose
        width={560}
      >
        <Form<ChannelFormValues> form={form} layout="vertical" onFinish={onFinish} initialValues={{ enabled: true }}>
          <Form.Item name="name" label="渠道名称">
            <Input placeholder="如：运维 TG 群、告警邮箱" />
          </Form.Item>
          <Form.Item name="type" label="渠道类型" rules={[{ required: true }]}>
            <Select
              disabled={!!editing}
              options={[
                { label: 'Telegram', value: 'telegram' },
                { label: '邮件', value: 'email' },
                { label: 'Webhook', value: 'webhook' },
              ]}
            />
          </Form.Item>
          {isTelegram ? (
            <>
              <Form.Item
                name="bot_token"
                label={editing ? 'Bot Token（留空表示不改）' : 'Bot Token'}
                rules={editing ? [] : [{ required: true, message: '请输入 Bot Token' }]}
                tooltip="找 @BotFather 创建机器人后获取"
              >
                <Input.Password placeholder="123456:ABC-DEF..." autoComplete="new-password" />
              </Form.Item>
              <Form.Item name="chat_id" label="Chat ID" rules={[{ required: true, message: '请输入 Chat ID' }]}>
                <Input placeholder="群组或个人聊天的 chat_id" />
              </Form.Item>
              <Alert
                type="info"
                showIcon={false}
                style={{ marginTop: -12, marginBottom: 24 }}
                message="如何获取 Chat ID？"
                description={
                  <div style={{ fontSize: 12, lineHeight: 1.8 }}>
                    <div>1. 个人聊天：Telegram 里搜 @userinfobot（或 @getmyid_bot），发任意消息，回复的 ID 就是 chat id。</div>
                    <div>
                      2. 通用方法：先给你的 bot 发条消息（群组：把 bot 拉进群并发一条消息），再在浏览器打开{' '}
                      <Text code>https://api.telegram.org/bot&lt;你的Token&gt;/getUpdates</Text>
                      ，在返回的 JSON 里找 <Text code>&quot;chat&quot;:&#123;&quot;id&quot;: 数字&#125;</Text>。
                    </div>
                    <div>3. 注意：群组和频道的 chat id 是负数（超级群以 -100 开头），填的时候负号也要带上；getUpdates 返回空时，先给 bot 发消息再查。</div>
                  </div>
                }
              />
            </>
          ) : isWebhook ? (
            <>
              <Form.Item
                name="webhook_url"
                label="Webhook 地址"
                rules={[
                  { required: true, message: '请输入 Webhook 地址' },
                  { type: 'url', message: '须为合法的 http(s) 地址' },
                ]}
                tooltip="所有通知（换班、熔断、超限停机、均衡切换等）都会 POST JSON 到这个地址"
              >
                <Input placeholder="https://example.com/hooks/zy-panel" autoComplete="off" />
              </Form.Item>
              <Form.Item
                name="webhook_secret"
                label={editing ? '签名密钥（可选，留空表示不改）' : '签名密钥（可选）'}
                tooltip="填了之后，每次请求会用它对请求体做 HMAC-SHA256 签名，放 X-ZyPanel-Signature 头；密钥加密存储"
              >
                <Input.Password placeholder="留空则不签名" autoComplete="new-password" />
              </Form.Item>
              <Alert
                type="info"
                showIcon={false}
                style={{ marginTop: -12, marginBottom: 24 }}
                message="请求格式"
                description={
                  <div style={{ fontSize: 12, lineHeight: 1.8 }}>
                    <div>
                      POST JSON，字段：<Text code>event</Text>（事件标识，如 test）、<Text code>title</Text>、
                      <Text code>message</Text>、<Text code>source</Text>（固定 zy-panel）、
                      <Text code>time</Text>（ISO 8601 UTC）。
                    </div>
                    <div>
                      验签：<Text code>X-ZyPanel-Signature</Text> = HMAC-SHA256(密钥, 原始请求体) 的十六进制。
                      接收端返回 2xx 视为送达；失败只记日志，不重试。
                    </div>
                  </div>
                }
              />
            </>
          ) : (
            <>
              <Space style={{ display: 'flex' }} size={16}>
                <Form.Item name="smtp_host" label="SMTP 服务器" rules={[{ required: true, message: '请输入 SMTP 服务器' }]} style={{ flex: 2 }}>
                  <Input placeholder="如：smtp.gmail.com" />
                </Form.Item>
                <Form.Item name="smtp_port" label="端口" style={{ flex: 1 }}>
                  <InputNumber min={1} max={65535} style={{ width: '100%' }} placeholder="587" />
                </Form.Item>
              </Space>
              <Form.Item name="smtp_user" label="SMTP 用户名" rules={[{ required: true, message: '请输入用户名' }]}>
                <Input placeholder="登录邮箱" autoComplete="username" />
              </Form.Item>
              <Form.Item name="smtp_pass" label={editing ? 'SMTP 密码（留空表示不改）' : 'SMTP 密码'} rules={editing ? [] : [{ required: true, message: '请输入密码' }]}>
                <Input.Password placeholder="密码或应用专用密码" autoComplete="new-password" />
              </Form.Item>
              <Form.Item name="from_addr" label="发件人地址（可选）" tooltip="为空则使用 SMTP 用户名">
                <Input placeholder="如：alerts@example.com" />
              </Form.Item>
              <Form.Item
                name="to_addrs"
                label="收件人"
                rules={[{ required: true, message: '请至少填写一个收件人' }]}
                tooltip="每行一个邮箱地址"
              >
                <Input.TextArea rows={3} placeholder={'ops@example.com\nadmin@example.com'} />
              </Form.Item>
            </>
          )}
          <Form.Item name="enabled" label="启用" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
      <TestResultModal result={testResult} open={testResultOpen} onClose={() => setTestResultOpen(false)} />
    </Card>
    </div>
  );
}
