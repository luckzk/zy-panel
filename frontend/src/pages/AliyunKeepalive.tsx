import { useCallback, useEffect, useState } from 'react';
import {
  Button, Card, Form, InputNumber, Modal, Popconfirm, Select, Space, Switch, Table, Tag, TimePicker, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { listTenants, listTenantRegions, type TenantOption } from '../api/tenants';
import { listInstances } from '../api/instances';
import type { Instance } from '../types';
import {
  createAliKeepalive, deleteAliKeepalive, listAliKeepalives, updateAliKeepalive,
  type AliKeepalive,
} from '../api/aliyun';
import { getProviderMeta } from '../providers/registry';

const meta = getProviderMeta('aliyun');

/** 实例状态文案（后端返回归一化状态值） */
const INSTANCE_STATUS_TEXT: Record<string, string> = {
  RUNNING: '运行中', STOPPED: '已停止', STARTING: '启动中',
  PENDING: '启动中', STOPPING: '停止中', TERMINATED: '已释放', UNKNOWN: '未知',
};
const INSTANCE_STATUS_COLOR: Record<string, string> = {
  RUNNING: 'success', STOPPED: 'default', STARTING: 'processing',
  PENDING: 'processing', STOPPING: 'warning', TERMINATED: 'error', UNKNOWN: 'default',
};
const LAST_ACTION_TEXT: Record<string, string> = {
  running: '运行中', started: '已下发开机', recovered: '已恢复运行',
  starting: '启动中', paused_window: '窗口暂停', deferred_over_limit: '超限暂缓',
  failed: '失败', skipped: '跳过',
};

function statusTag(r: AliKeepalive) {
  if (r.deferred_over_limit) return <Tag color="error">超限暂缓</Tag>;
  if (r.window_paused) return <Tag color="warning">窗口暂停</Tag>;
  if (!r.in_window) return <Tag>窗口外</Tag>;
  if (r.instance_status === null) return <Tag color="error">实例不存在</Tag>;
  return (
    <Tag color={INSTANCE_STATUS_COLOR[r.instance_status] || 'default'}>
      {INSTANCE_STATUS_TEXT[r.instance_status] || r.instance_status}
    </Tag>
  );
}

/** 阿里云单机保活：停机即拉起，可限运行窗口，超限时让位给流量保护 */
export default function AliyunKeepalive() {
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [tenantId, setTenantId] = useState<number>();
  // 页面级地域：只影响实例下拉可选范围与新建校验；已保存的保活按创建时存的地域执行
  const [regions, setRegions] = useState<{ value: string; label: string }[]>([]);
  const [regionId, setRegionId] = useState<string>();
  const [rows, setRows] = useState<AliKeepalive[]>([]);
  const [instances, setInstances] = useState<Instance[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<AliKeepalive | null>(null);
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();

  useEffect(() => {
    listTenants().then((ts) => {
      const alis = ts.filter((t) => t.provider === 'aliyun');
      setTenants(alis);
      if (alis.length > 0) setTenantId(alis[0].id);
    }).catch(() => setTenants([]));
  }, []);

  const fetchRows = useCallback(async (tid: number, region?: string) => {
    setLoading(true);
    try {
      const [list, inst] = await Promise.all([
        listAliKeepalives(tid),
        listInstances({ tenant_id: tid, page_size: 100, region_id: region }, '').catch(() => ({ items: [], total: 0 })),
      ]);
      setRows(list);
      setInstances(inst.items);
    } catch {
      message.error('查询失败');
    } finally {
      setLoading(false);
    }
  }, []);

  // 切租户时地域列表重拉、地域重置为新租户的存的地域，实例下拉按新地域重查
  useEffect(() => {
    if (tenantId === undefined) return;
    listTenantRegions(tenantId)
      .then((rs) => setRegions(rs.map((r) => ({ value: r.id, label: r.name ? `${r.name}（${r.id}）` : r.id }))))
      .catch(() => setRegions([]));
    const t = tenants.find((x) => x.id === tenantId);
    setRegionId(t?.region || undefined);
  }, [tenantId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (tenantId !== undefined) fetchRows(tenantId, regionId);
  }, [tenantId, regionId, fetchRows]);

  // 保活每 60 秒巡检一次，页面 30 秒刷新一次状态
  useEffect(() => {
    if (tenantId === undefined) return;
    if (!rows.some((r) => r.enabled)) return;
    const timer = setInterval(() => fetchRows(tenantId, regionId), 30000);
    return () => clearInterval(timer);
  }, [tenantId, regionId, rows, fetchRows]);

  const openCreate = () => {
    if (tenantId === undefined) return;
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({ enabled: true });
    setModalOpen(true);
  };

  const openEdit = (r: AliKeepalive) => {
    setEditing(r);
    form.resetFields();
    form.setFieldsValue({
      instance_id: r.instance_id,
      enabled: r.enabled,
      start_time: r.start_time ? dayjs(r.start_time, 'HH:mm') : null,
      end_time: r.end_time ? dayjs(r.end_time, 'HH:mm') : null,
      start_day: r.start_day ?? null,
      end_day: r.end_day ?? null,
    });
    setModalOpen(true);
  };

  /** 窗口校验（与后端 validate_window 同规则）：时段/日期两端须同时填 */
  const checkWindow = (v: Record<string, unknown>): string | null => {
    const st = (v.start_time as { format?: (f: string) => string } | null)?.format?.('HH:mm') ?? null;
    const et = (v.end_time as { format?: (f: string) => string } | null)?.format?.('HH:mm') ?? null;
    if ((st === null) !== (et === null)) return '运行窗口的开始、结束时间须同时填写';
    const sd = v.start_day as number | null | undefined;
    const ed = v.end_day as number | null | undefined;
    if ((sd == null) !== (ed == null)) return '运行窗口的开始、结束日期须同时填写';
    if (sd != null && ed != null && !(sd >= 1 && sd <= ed && ed <= 31)) {
      return '运行窗口日期须为 1–31 号，且开始日期不大于结束日期';
    }
    return null;
  };

  const onFinish = async (values: Record<string, unknown>) => {
    if (tenantId === undefined) return;
    const winErr = checkWindow(values);
    if (winErr) { message.error(winErr); return; }
    const startTime = (values.start_time as { format?: (f: string) => string } | null)?.format?.('HH:mm') ?? null;
    const endTime = (values.end_time as { format?: (f: string) => string } | null)?.format?.('HH:mm') ?? null;
    setSaving(true);
    try {
      if (editing) {
        await updateAliKeepalive(editing.id, {
          tenant_id: tenantId,
          instance_id: editing.instance_id,
          start_time: startTime,
          end_time: endTime,
          start_day: (values.start_day as number | null) ?? null,
          end_day: (values.end_day as number | null) ?? null,
          enabled: values.enabled as boolean,
        });
        message.success('保活配置已更新');
      } else {
        await createAliKeepalive({
          tenant_id: tenantId,
          instance_id: String(values.instance_id),
          start_time: startTime,
          end_time: endTime,
          start_day: (values.start_day as number | null) ?? null,
          end_day: (values.end_day as number | null) ?? null,
          enabled: values.enabled as boolean,
          region_id: regionId,
        });
        message.success('保活已创建，巡检每 60 秒执行一次');
      }
      setModalOpen(false);
      fetchRows(tenantId, regionId);
    } finally {
      setSaving(false);
    }
  };

  const toggleEnabled = async (r: AliKeepalive, enabled: boolean) => {
    if (tenantId === undefined) return;
    try {
      await updateAliKeepalive(r.id, {
        tenant_id: tenantId,
        instance_id: r.instance_id,
        start_time: r.start_time,
        end_time: r.end_time,
        start_day: r.start_day,
        end_day: r.end_day,
        enabled,
      });
      message.success(enabled ? '保活已启用' : '保活已停用');
      fetchRows(tenantId, regionId);
    } catch {
      /* 失败已由拦截器提示 */
    }
  };

  const doDelete = async (r: AliKeepalive) => {
    if (tenantId === undefined) return;
    await deleteAliKeepalive(r.id, tenantId);
    message.success('保活配置已删除，实例本身不受影响');
    fetchRows(tenantId, regionId);
  };

  const columns: ColumnsType<AliKeepalive> = [
    {
      title: '实例', key: 'instance', width: 260,
      render: (_, r) => (
        <div>
          <div>{r.instance_name || r.instance_id}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>{r.instance_id}</div>
        </div>
      ),
    },
    { title: '地域', dataIndex: 'region_id', key: 'region', width: 130, render: (v: string | null) => v || '—' },
    {
      title: '启用', key: 'enabled', width: 80,
      render: (_, r) => <Switch checked={r.enabled} onChange={(v) => toggleEnabled(r, v)} />,
    },
    {
      title: '运行窗口', dataIndex: 'window_text', key: 'window', width: 220,
      render: (v: string) => v || '不限（全天全月）',
    },
    { title: '当前状态', key: 'status', width: 110, render: (_, r) => statusTag(r) },
    {
      title: '上次操作', key: 'last', width: 150,
      render: (_, r) => (
        <div>
          <div>{r.last_action ? (LAST_ACTION_TEXT[r.last_action] || r.last_action) : '-'}</div>
          {r.last_action_at && (
            <div style={{ fontSize: 12, color: '#8c8c8c' }}>{r.last_action_at.replace('T', ' ').slice(0, 19)}</div>
          )}
        </div>
      ),
    },
    {
      title: '尝试 / 错误', key: 'err', ellipsis: true,
      render: (_, r) => r.last_error
        ? <span style={{ color: '#cf1322' }}>{r.last_error.slice(0, 80)}</span>
        : (r.start_attempts > 0 ? `已尝试开机 ${r.start_attempts} 次` : '-'),
    },
    {
      title: '操作', key: 'op', width: 150, fixed: 'right',
      render: (_, r) => (
        <Space>
          <Button size="small" onClick={() => openEdit(r)}>编辑</Button>
          <Popconfirm title={`确定删除 ${r.instance_name} 的保活配置？`} onConfirm={() => doDelete(r)}>
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const usedInstanceIds = new Set(rows.map((r) => r.instance_id));
  const selectableInstances = instances.filter((i) => !usedInstanceIds.has(i.id));

  return (
    <div>
      <Card
        title={
          <Space>
            单机保活
            <Tag color={meta.color}>{meta.short}</Tag>
          </Space>
        }
        extra={<Button type="primary" disabled={tenantId === undefined} onClick={openCreate}>新建保活</Button>}
      >
        <Space style={{ marginBottom: 8 }}>
          <Select
            style={{ width: 280 }}
            placeholder="选择阿里云租户"
            value={tenantId}
            onChange={setTenantId}
            options={tenants.map((t) => ({ value: t.id, label: `${t.name}（${t.region}）` }))}
          />
          <Select
            style={{ width: 280 }}
            placeholder="选择地域"
            value={regionId}
            onChange={setRegionId}
            options={regions}
            showSearch
            optionFilterProp="label"
          />
        </Space>
        <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
          地域仅用于选择实例，新建保活时按该地域校验实例；已保存的保活按创建时存的地域执行，不会被改写。
        </div>
        <Table<AliKeepalive>
          rowKey="id" columns={columns} dataSource={rows} loading={loading}
          scroll={{ x: 1100 }} pagination={{ showTotal: (t) => `共 ${t} 条保活` }}
        />
      </Card>

      <Modal
        title={editing ? `编辑保活：${editing.instance_name}` : '新建保活'}
        open={modalOpen}
        onCancel={() => setModalOpen(false)}
        footer={null}
        width={560}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={onFinish}>
          <Form.Item label="实例" name="instance_id" rules={[{ required: true, message: '请选择实例' }]}>
            <Select
              placeholder="选择要保活的实例"
              showSearch
              optionFilterProp="label"
              disabled={editing !== null}
              options={selectableInstances.map((i) => ({ value: i.id, label: `${i.name}（${i.id}）` }))}
            />
          </Form.Item>
          <Form.Item label="启用保活" name="enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Space style={{ width: '100%' }} size={12}>
            <Form.Item label="每天开始时间" name="start_time" style={{ flex: 1 }} tooltip="留空 = 不限时段；填了就要和结束时间一起填">
              <TimePicker format="HH:mm" style={{ width: '100%' }} placeholder="如 08:00" />
            </Form.Item>
            <Form.Item label="每天结束时间" name="end_time" style={{ flex: 1 }} tooltip="结束早于开始表示跨天（如 20:00–06:00）；填 00:00 表示到午夜；起止相同 = 全天">
              <TimePicker format="HH:mm" style={{ width: '100%' }} placeholder="如 20:00" />
            </Form.Item>
          </Space>
          <Space style={{ width: '100%' }} size={12}>
            <Form.Item label="每月开始日期" name="start_day" style={{ flex: 1 }} tooltip="留空 = 不限日期；填了就要和结束日期一起填">
              <InputNumber min={1} max={31} style={{ width: '100%' }} placeholder="如 1" />
            </Form.Item>
            <Form.Item label="每月结束日期" name="end_day" style={{ flex: 1 }} tooltip="超过当月天数按月末截断（如 2 月填 31 日即到月末）">
              <InputNumber min={1} max={31} style={{ width: '100%' }} placeholder="如 16" />
            </Form.Item>
          </Space>
          <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
            时段与日期取交集，都留空即全天全月保活。窗口外自动停机且不发通知，回到窗口内同一轮恢复开机；
            流量超限时保活让位，绝不拉起超限实例。
          </div>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={saving}>
              {editing ? '保存修改' : '创建保活'}
            </Button>
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
