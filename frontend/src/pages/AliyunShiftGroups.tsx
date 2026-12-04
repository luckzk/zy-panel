import { useCallback, useEffect, useState } from 'react';
import {
  Button, Card, DatePicker, Form, Input, InputNumber, Modal, Popconfirm, Select, Space, Switch, Table, Tag, TimePicker, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { listTenants, listTenantRegions, type TenantOption } from '../api/tenants';
import { listInstances } from '../api/instances';
import type { Instance } from '../types';
import {
  addAliShiftMember, createAliShiftGroup, deleteAliShiftGroup, deleteAliShiftMember,
  listAliShiftGroups, listAliShiftRuns, manualAliShift, resetAliShiftBreaker,
  updateAliShiftGroup, updateAliShiftMember,
  type AliShiftGroup, type AliShiftMember, type AliShiftRun,
} from '../api/aliyun';
import { getProviderMeta } from '../providers/registry';

const meta = getProviderMeta('aliyun');

/** 轮换模式文案 */
const MODE_OPTIONS = [
  { label: '按工时轮换（一天一轮，按工时累加）', value: 'hours' as const },
  { label: '固定时刻表（一天一轮，按上班时刻分段）', value: 'timetable' as const },
  { label: '按月轮换（一月一轮，按天数）', value: 'monthly' as const },
];

/** 实例状态文案（后端返回归一化状态值） */
const INSTANCE_STATUS_TEXT: Record<string, string> = {
  RUNNING: '运行中', STOPPED: '已停止', STARTING: '启动中',
  PENDING: '启动中', STOPPING: '停止中', TERMINATED: '已释放', UNKNOWN: '未知',
};
const INSTANCE_STATUS_COLOR: Record<string, string> = {
  RUNNING: 'success', STOPPED: 'default', STARTING: 'processing',
  PENDING: 'processing', STOPPING: 'warning', TERMINATED: 'error', UNKNOWN: 'default',
};
const RUN_PHASE_TEXT: Record<string, string> = {
  pending: '待开始', switching: '换班中', settled: '已结算', failover: '故障转移',
  manual: '手动换班', breaker: '熔断', error: '异常',
};
const RUN_PHASE_COLOR: Record<string, string> = {
  pending: 'default', switching: 'processing', settled: 'success', failover: 'warning',
  manual: 'blue', breaker: 'error', error: 'error',
};

function fmtTs(ts: number | null): string {
  if (!ts) return '-';
  const d = new Date(ts * 1000);
  return Number.isNaN(d.getTime()) ? '-' : d.toLocaleString();
}

function fmtSlot(ts: number): string {
  return fmtTs(ts);
}

/** 阿里云联合换班：多台实例按排班轮流当班，先开当班、确认运行再停旧当班 */
export default function AliyunShiftGroups() {
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [tenantId, setTenantId] = useState<number>();
  // 页面级地域：只影响实例下拉可选范围与加成员校验；已保存的成员按加组时存的地域执行
  const [regions, setRegions] = useState<{ value: string; label: string }[]>([]);
  const [regionId, setRegionId] = useState<string>();
  const [groups, setGroups] = useState<AliShiftGroup[]>([]);
  const [instances, setInstances] = useState<Instance[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [runs, setRuns] = useState<AliShiftRun[]>([]);
  const [runsLoading, setRunsLoading] = useState(false);

  const [groupModalOpen, setGroupModalOpen] = useState(false);
  const [editingGroup, setEditingGroup] = useState<AliShiftGroup | null>(null);
  const [groupSaving, setGroupSaving] = useState(false);
  const [groupForm] = Form.useForm();

  const [memberModalOpen, setMemberModalOpen] = useState(false);
  const [editingMember, setEditingMember] = useState<AliShiftMember | null>(null);
  const [memberSaving, setMemberSaving] = useState(false);
  const [memberForm] = Form.useForm();

  const [manualModalOpen, setManualModalOpen] = useState(false);
  const [manualGroup, setManualGroup] = useState<AliShiftGroup | null>(null);
  const [manualSaving, setManualSaving] = useState(false);
  const [manualForm] = Form.useForm();

  const selected = groups.find((g) => g.id === selectedId) ?? null;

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
        listAliShiftGroups(tid),
        listInstances({ tenant_id: tid, page_size: 100, region_id: region }, '').catch(() => ({ items: [], total: 0 })),
      ]);
      setGroups(list);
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

  const fetchRuns = useCallback(async (groupId: number, tid: number) => {
    setRunsLoading(true);
    try {
      setRuns(await listAliShiftRuns(groupId, tid));
    } catch {
      setRuns([]);
    } finally {
      setRunsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (selectedId !== null && tenantId !== undefined) fetchRuns(selectedId, tenantId);
    else setRuns([]);
  }, [selectedId, tenantId, fetchRuns]);

  // 换班主轮询每 60 秒一次，页面 30 秒刷新一次状态
  useEffect(() => {
    if (tenantId === undefined) return;
    if (!groups.some((g) => g.enabled)) return;
    const timer = setInterval(() => fetchRows(tenantId, regionId), 30000);
    return () => clearInterval(timer);
  }, [tenantId, regionId, groups, fetchRows]);

  const openCreateGroup = () => {
    if (tenantId === undefined) return;
    setEditingGroup(null);
    groupForm.resetFields();
    groupForm.setFieldsValue({ rotation_mode: 'hours', enabled: true });
    setGroupModalOpen(true);
  };

  const openEditGroup = (g: AliShiftGroup) => {
    setEditingGroup(g);
    groupForm.resetFields();
    groupForm.setFieldsValue({
      name: g.name,
      rotation_mode: g.rotation_mode,
      anchor_at: g.anchor_at ? dayjs(g.anchor_at * 1000) : null,
      enabled: g.enabled,
    });
    setGroupModalOpen(true);
  };

  const onGroupFinish = async (values: Record<string, unknown>) => {
    if (tenantId === undefined) return;
    const anchor = (values.anchor_at as { unix?: () => number } | null)?.unix?.() ?? null;
    setGroupSaving(true);
    try {
      if (editingGroup) {
        await updateAliShiftGroup(editingGroup.id, {
          tenant_id: tenantId,
          name: String(values.name),
          rotation_mode: values.rotation_mode as 'hours' | 'timetable' | 'monthly',
          anchor_at: anchor,
          enabled: values.enabled as boolean,
        });
        message.success('换班组已更新');
      } else {
        await createAliShiftGroup({
          tenant_id: tenantId,
          name: String(values.name),
          rotation_mode: values.rotation_mode as 'hours' | 'timetable' | 'monthly',
          anchor_at: anchor,
          enabled: values.enabled as boolean,
        });
        message.success('换班组已创建，先加成员再开始轮换');
      }
      setGroupModalOpen(false);
      fetchRows(tenantId, regionId);
    } finally {
      setGroupSaving(false);
    }
  };

  const doDeleteGroup = async (g: AliShiftGroup) => {
    if (tenantId === undefined) return;
    await deleteAliShiftGroup(g.id, tenantId);
    if (selectedId === g.id) setSelectedId(null);
    message.success('换班组已删除，成员与班次记录一并删除，实例本身不受影响');
    fetchRows(tenantId, regionId);
  };

  const doResetBreaker = async (g: AliShiftGroup) => {
    if (tenantId === undefined) return;
    await resetAliShiftBreaker(g.id, tenantId);
    message.success('熔断已重置，下轮恢复换班');
    fetchRows(tenantId, regionId);
  };

  const openManual = (g: AliShiftGroup) => {
    setManualGroup(g);
    manualForm.resetFields();
    manualForm.setFieldsValue({ target_instance_id: null });
    setManualModalOpen(true);
  };

  const onManualFinish = async (values: Record<string, unknown>) => {
    if (tenantId === undefined || !manualGroup) return;
    setManualSaving(true);
    try {
      const res = await manualAliShift(
        manualGroup.id, tenantId,
        (values.target_instance_id as string | null) ?? null,
      );
      message.success(res.note || '已触发手动换班');
      setManualModalOpen(false);
      fetchRows(tenantId, regionId);
    } finally {
      setManualSaving(false);
    }
  };

  const openAddMember = () => {
    if (!selected || tenantId === undefined) return;
    setEditingMember(null);
    memberForm.resetFields();
    memberForm.setFieldsValue({
      hours: 12, days: 10, start_time: null, position: selected.members.length, enabled: true,
    });
    setMemberModalOpen(true);
  };

  const openEditMember = (m: AliShiftMember) => {
    setEditingMember(m);
    memberForm.resetFields();
    memberForm.setFieldsValue({
      instance_id: m.instance_id,
      hours: m.hours, days: m.days,
      start_time: m.start_time ? dayjs(m.start_time, 'HH:mm') : null,
      position: m.position, enabled: m.enabled,
    });
    setMemberModalOpen(true);
  };

  const onMemberFinish = async (values: Record<string, unknown>) => {
    if (!selected || tenantId === undefined) return;
    const startTime = (values.start_time as { format?: (f: string) => string } | null)?.format?.('HH:mm') ?? null;
    setMemberSaving(true);
    try {
      if (editingMember) {
        await updateAliShiftMember(selected.id, editingMember.id, {
          tenant_id: tenantId,
          instance_id: editingMember.instance_id,
          hours: (values.hours as number | null) ?? null,
          days: (values.days as number | null) ?? null,
          start_time: startTime,
          position: (values.position as number | null) ?? null,
          enabled: values.enabled as boolean,
        });
        message.success('成员已更新');
      } else {
        await addAliShiftMember(selected.id, {
          tenant_id: tenantId,
          instance_id: String(values.instance_id),
          hours: (values.hours as number | null) ?? null,
          days: (values.days as number | null) ?? null,
          start_time: startTime,
          position: (values.position as number | null) ?? null,
          enabled: values.enabled as boolean,
          region_id: regionId,
        });
        message.success('成员已加入换班组');
      }
      setMemberModalOpen(false);
      fetchRows(tenantId, regionId);
    } finally {
      setMemberSaving(false);
    }
  };

  const doDeleteMember = async (m: AliShiftMember) => {
    if (!selected || tenantId === undefined) return;
    await deleteAliShiftMember(selected.id, m.id, tenantId);
    message.success('成员已移出换班组，实例本身不受影响');
    fetchRows(tenantId, regionId);
  };

  const toggleMember = async (m: AliShiftMember, enabled: boolean) => {
    if (!selected || tenantId === undefined) return;
    try {
      await updateAliShiftMember(selected.id, m.id, {
        tenant_id: tenantId,
        instance_id: m.instance_id,
        hours: m.hours, days: m.days, start_time: m.start_time,
        position: m.position, enabled,
      });
      message.success(enabled ? '成员已启用' : '成员已停用（退出轮换）');
      fetchRows(tenantId, regionId);
    } catch {
      /* 失败已由拦截器提示 */
    }
  };

  const toggleGroup = async (g: AliShiftGroup, enabled: boolean) => {
    if (tenantId === undefined) return;
    try {
      await updateAliShiftGroup(g.id, {
        tenant_id: tenantId,
        name: g.name,
        rotation_mode: g.rotation_mode,
        anchor_at: g.anchor_at,
        enabled,
      });
      message.success(enabled ? '换班组已启用' : '换班组已停用');
      fetchRows(tenantId, regionId);
    } catch {
      /* 失败已由拦截器提示 */
    }
  };

  const groupColumns: ColumnsType<AliShiftGroup> = [
    {
      title: '换班组', key: 'name', width: 200,
      render: (_, g) => (
        <div>
          <div>{g.name}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>{g.rotation_mode_label} · {g.member_count} 台成员</div>
        </div>
      ),
    },
    {
      title: '启用', key: 'enabled', width: 80,
      render: (_, g) => <Switch checked={g.enabled} onChange={(v) => toggleGroup(g, v)} />,
    },
    {
      title: '当前当班', key: 'duty', width: 220,
      render: (_, g) => g.current_duty_instance_id ? (
        <div>
          <div>{g.current_duty_instance_name || g.current_duty_instance_id}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>
            本班开始 {fmtSlot(g.current_slot ?? 0)}
          </div>
        </div>
      ) : '—',
    },
    {
      title: '下一班', key: 'next', width: 160,
      render: (_, g) => fmtTs(g.next_switch_at),
    },
    {
      title: '状态', key: 'status', width: 130,
      render: (_, g) => {
        if (g.breaker) return <Tag color="error">熔断：{g.breaker_reason || '无可用成员'}</Tag>;
        if (g.open_run_phase) return <Tag color={RUN_PHASE_COLOR[g.open_run_phase] || 'default'}>{RUN_PHASE_TEXT[g.open_run_phase] || g.open_run_phase}</Tag>;
        return <Tag color="success">正常</Tag>;
      },
    },
    {
      title: '操作', key: 'op', width: 260, fixed: 'right',
      render: (_, g) => (
        <Space wrap>
          <Button size="small" onClick={() => setSelectedId(g.id)}>成员 / 历史</Button>
          <Button size="small" onClick={() => openManual(g)} disabled={!g.enabled || g.breaker || g.member_count < 1}>
            立即换班
          </Button>
          {g.breaker && <Button size="small" onClick={() => doResetBreaker(g)}>重置熔断</Button>}
          <Button size="small" onClick={() => openEditGroup(g)}>编辑</Button>
          <Popconfirm title={`确定删除换班组 ${g.name} 吗？成员与班次记录一并删除，实例本身不受影响。`} onConfirm={() => doDeleteGroup(g)}>
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const usedInstanceIds = new Set(groups.flatMap((g) => g.members.map((m) => m.instance_id)));
  const selectableInstances = instances.filter((i) => !usedInstanceIds.has(i.id)
    || (editingMember !== null && i.id === editingMember.instance_id));

  const memberColumns: ColumnsType<AliShiftMember> = [
    {
      title: '顺序', dataIndex: 'position', key: 'position', width: 60,
    },
    {
      title: '实例', key: 'instance', width: 260,
      render: (_, m) => (
        <div>
          <div>{m.instance_name || m.instance_id}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>{m.instance_id}</div>
        </div>
      ),
    },
    { title: '地域', dataIndex: 'region_id', key: 'region', width: 130, render: (v: string | null) => v || '—' },
    {
      title: '启用', key: 'enabled', width: 80,
      render: (_, m) => <Switch checked={m.enabled} onChange={(v) => toggleMember(m, v)} />,
    },
    {
      title: '排班凭据', key: 'cred', width: 180,
      render: (_, m) => {
        if (!selected) return '-';
        if (selected.rotation_mode === 'monthly') return `每轮 ${m.days} 天`;
        if (selected.rotation_mode === 'timetable') return `上班 ${m.start_time ?? '-'}`;
        return `每班 ${m.hours} 小时`;
      },
    },
    {
      title: '当前状态', key: 'status', width: 120,
      render: (_, m) => {
        if (m.over_limit) return <Tag color="error">超限暂缓</Tag>;
        if (m.instance_status === null) return <Tag color="error">实例不存在</Tag>;
        return (
          <Tag color={INSTANCE_STATUS_COLOR[m.instance_status] || 'default'}>
            {INSTANCE_STATUS_TEXT[m.instance_status] || m.instance_status}
          </Tag>
        );
      },
    },
    {
      title: '操作', key: 'op', width: 150, fixed: 'right',
      render: (_, m) => (
        <Space>
          <Button size="small" onClick={() => openEditMember(m)}>编辑</Button>
          <Popconfirm title={`确定把 ${m.instance_name} 移出换班组吗？实例本身不受影响。`} onConfirm={() => doDeleteMember(m)}>
            <Button size="small" danger>移除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const runColumns: ColumnsType<AliShiftRun> = [
    {
      title: '班次开始', key: 'slot', width: 180,
      render: (_, r) => fmtSlot(r.slot),
    },
    {
      title: '排班当班', key: 'scheduled', width: 200,
      render: (_, r) => r.scheduled_instance_id || '-',
    },
    {
      title: '实际当班', key: 'duty', width: 200,
      render: (_, r) => r.duty_instance_id || '-',
    },
    {
      title: '状态', key: 'phase', width: 110,
      render: (_, r) => (
        <Tag color={RUN_PHASE_COLOR[r.phase] || 'default'}>{RUN_PHASE_TEXT[r.phase] || r.phase}</Tag>
      ),
    },
    {
      title: '说明', key: 'note', ellipsis: true,
      render: (_, r) => {
        const parts: string[] = [];
        if (r.manual) parts.push('手动换班');
        if (r.failover) parts.push(`故障转移（${r.failover_reason === 'traffic' ? '超限' : '起不来'}，原当班 ${r.failover_from}）`);
        if (r.start_attempts > 0) parts.push(`开机尝试 ${r.start_attempts} 次`);
        if (r.notes) parts.push(r.notes);
        return parts.join('；') || '-';
      },
    },
  ];

  return (
    <div>
      <Card
        title={
          <Space>
            联合换班
            <Tag color={meta.color}>{meta.short}</Tag>
          </Space>
        }
        extra={<Button type="primary" disabled={tenantId === undefined} onClick={openCreateGroup}>新建换班组</Button>}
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
          地域仅用于选择实例，加成员时按该地域校验实例；已保存的成员按加组时存的地域执行，不会被改写。
        </div>
        <Table<AliShiftGroup>
          rowKey="id" columns={groupColumns} dataSource={groups} loading={loading}
          scroll={{ x: 1100 }} pagination={{ showTotal: (t) => `共 ${t} 个换班组` }}
          rowClassName={(g) => (g.id === selectedId ? 'ant-table-row-selected' : '')}
        />
        <div style={{ fontSize: 12, color: '#8c8c8c', marginTop: 8 }}>
          换班顺序：先开新当班、确认运行后再停旧当班，最后同步 DNS。一台实例最多只属于一个流程
          （保活 / 一个换班组 / 一个均衡组）。当班实例流量超限或连续开机失败时自动故障转移，
          组内无可用成员时熔断并通知一次，人工重置后恢复。
        </div>
      </Card>

      {selected && (
        <Card
          title={`成员：${selected.name}（${selected.rotation_mode_label}）`}
          style={{ marginTop: 16 }}
          extra={<Button type="primary" size="small" onClick={openAddMember}>添加成员</Button>}
        >
          <Table<AliShiftMember>
            rowKey="id" columns={memberColumns} dataSource={selected.members}
            pagination={false} scroll={{ x: 900 }}
          />
        </Card>
      )}

      {selected && (
        <Card title={`班次历史：${selected.name}`} style={{ marginTop: 16 }}>
          <Table<AliShiftRun>
            rowKey="slot" columns={runColumns} dataSource={runs} loading={runsLoading}
            pagination={{ pageSize: 10, showTotal: (t) => `共 ${t} 条班次` }} scroll={{ x: 900 }}
          />
        </Card>
      )}

      {/* 新建 / 编辑换班组 */}
      <Modal
        title={editingGroup ? `编辑换班组：${editingGroup.name}` : '新建换班组'}
        open={groupModalOpen}
        onCancel={() => setGroupModalOpen(false)}
        footer={null}
        width={560}
        destroyOnClose
      >
        <Form form={groupForm} layout="vertical" onFinish={onGroupFinish}>
          <Form.Item label="组名" name="name" rules={[{ required: true, message: '请输入组名' }]}>
            <Input placeholder="如：双机轮换" />
          </Form.Item>
          <Form.Item label="轮换模式" name="rotation_mode" rules={[{ required: true }]}>
            <Select options={MODE_OPTIONS} />
          </Form.Item>
          <Form.Item label="轮换原点（可选）" name="anchor_at" tooltip="按工时轮换时，anchor 是轮换的起点；不填默认以当前时刻为原点、第一台当班。固定时刻表 / 按月轮换不看这个值。">
            <DatePicker showTime style={{ width: '100%' }} placeholder="不填 = 当前时刻" />
          </Form.Item>
          <Form.Item label="启用换班" name="enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
          <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
            按工时轮换：每位成员每班的工时在成员里填；固定时刻表：每位成员的上班时刻在成员里填；
            按月轮换：每位成员每轮的天数在成员里填，最后一位排到月末。全部时刻按上海时区算。
          </div>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={groupSaving}>
              {editingGroup ? '保存修改' : '创建换班组'}
            </Button>
          </Form.Item>
        </Form>
      </Modal>

      {/* 添加 / 编辑成员 */}
      <Modal
        title={editingMember ? `编辑成员：${editingMember.instance_name}` : `添加成员：${selected?.name ?? ''}`}
        open={memberModalOpen}
        onCancel={() => setMemberModalOpen(false)}
        footer={null}
        width={560}
        destroyOnClose
      >
        <Form form={memberForm} layout="vertical" onFinish={onMemberFinish}>
          <Form.Item label="实例" name="instance_id" rules={[{ required: true, message: '请选择实例' }]}>
            <Select
              placeholder="选择要加入换班组的实例"
              showSearch
              optionFilterProp="label"
              disabled={editingMember !== null}
              options={selectableInstances.map((i) => ({ value: i.id, label: `${i.name}（${i.id}）` }))}
            />
          </Form.Item>
          {selected?.rotation_mode === 'hours' && (
            <Form.Item label="每班工时（小时）" name="hours" rules={[{ required: true, message: '请填写工时' }]} tooltip="该成员每班值多少小时，须大于 0">
              <InputNumber min={0.5} max={744} step={0.5} style={{ width: '100%' }} />
            </Form.Item>
          )}
          {selected?.rotation_mode === 'monthly' && (
            <Form.Item label="每轮天数" name="days" rules={[{ required: true, message: '请填写天数' }]} tooltip="该成员每轮值多少天，1–31；最后一位排到月末">
              <InputNumber min={1} max={31} style={{ width: '100%' }} />
            </Form.Item>
          )}
          {selected?.rotation_mode === 'timetable' && (
            <Form.Item label="上班时刻" name="start_time" rules={[{ required: true, message: '请选择上班时刻' }]} tooltip="该成员每天从这个时刻开始当班，组内时刻须唯一">
              <TimePicker format="HH:mm" style={{ width: '100%' }} />
            </Form.Item>
          )}
          <Form.Item label="顺序" name="position" tooltip="轮换按此顺序循环，数字小的先当班">
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="启用成员" name="enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
          <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
            一台实例最多只属于一个流程：已在单机保活或另一个换班组里的实例不能加入。
          </div>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={memberSaving}>
              {editingMember ? '保存修改' : '加入换班组'}
            </Button>
          </Form.Item>
        </Form>
      </Modal>

      {/* 立即换班 */}
      <Modal
        title={`立即换班：${manualGroup?.name ?? ''}`}
        open={manualModalOpen}
        onCancel={() => setManualModalOpen(false)}
        footer={null}
        width={480}
        destroyOnClose
      >
        <Form form={manualForm} layout="vertical" onFinish={onManualFinish}>
          <Form.Item label="换到" name="target_instance_id" tooltip="不选 = 轮换顺序里的下一台">
            <Select
              placeholder="不选 = 下一台"
              allowClear
              options={(manualGroup?.members ?? [])
                .filter((m) => m.enabled && m.instance_id !== manualGroup?.current_duty_instance_id)
                .map((m) => ({ value: m.instance_id, label: `${m.instance_name}（${m.instance_id}）` }))}
            />
          </Form.Item>
          <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
            手动换班同样先开新当班、确认运行后再停旧当班。按工时轮换时轮换原点会平移；
            固定时刻表 / 按月轮换时只覆盖本班次，下一班次时钟重新接管。
          </div>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={manualSaving}>立即换班</Button>
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
