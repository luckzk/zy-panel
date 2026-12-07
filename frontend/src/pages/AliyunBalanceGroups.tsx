import { useCallback, useEffect, useState } from 'react';
import {
  Button, Card, Form, Input, InputNumber, Modal, Popconfirm, Select, Space, Switch, Table, Tag, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { listTenants, listTenantRegions, type TenantOption } from '../api/tenants';
import { listInstances } from '../api/instances';
import type { Instance } from '../types';
import {
  addAliBalanceMember, createAliBalanceGroup, deleteAliBalanceGroup, deleteAliBalanceMember,
  evaluateAliBalanceGroup, listAliBalanceGroups, listAliBalanceRuns, manualAliBalanceSwitch,
  resetAliBalanceExhausted, updateAliBalanceGroup, updateAliBalanceMember,
  type AliBalanceGroup, type AliBalanceMember, type AliBalanceRun,
} from '../api/aliyun';
import { getProviderMeta } from '../providers/registry';

const meta = getProviderMeta('aliyun');

/** 评估周期选项（小时） */
const PERIOD_OPTIONS = [
  { label: '每 1 小时评估', value: 1 },
  { label: '每 3 小时评估', value: 3 },
  { label: '每 6 小时评估', value: 6 },
  { label: '每 12 小时评估', value: 12 },
  { label: '每 24 小时评估', value: 24 },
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
const PHASE_TEXT: Record<string, string> = {
  idle: '正常', evaluating: '评估中', switching: '切换中', exhausted: '耗尽', disabled: '已停用',
};
const PHASE_COLOR: Record<string, string> = {
  idle: 'success', evaluating: 'processing', switching: 'processing', exhausted: 'error', disabled: 'default',
};
const RUN_PHASE_TEXT: Record<string, string> = {
  evaluated: '已评估', switching: '切换中', settled: '已结算', exhausted: '耗尽', skipped: '已跳过', error: '异常',
};
const RUN_PHASE_COLOR: Record<string, string> = {
  evaluated: 'default', switching: 'processing', settled: 'success', exhausted: 'error', skipped: 'default', error: 'error',
};
const OFF_DUTY_OPTIONS = [
  { label: '停机', value: 'stop' },
  { label: '保持运行', value: 'keep_running' },
];
const EVAL_ACTION_TEXT: Record<string, string> = {
  settled: '切换已结算', started: '已下发开机，等待目标运行', awaiting: '切换进行中，等待目标运行',
  start_failed: '切换目标开机失败，下一轮重试', error: '切换已放弃，下一评估点重试',
  evaluated: '已评估，无需切换', skipped: '本轮已跳过', exhausted: '组内无可用成员，已耗尽',
  not_due: '未到评估整点', already_evaluated: '本评估点已评估过', no_members: '组内无启用成员',
  exhausted_wait: '组已耗尽，每小时复查一次', failed: '评估异常',
};

function fmtTs(ts: number | null): string {
  if (!ts) return '-';
  const d = new Date(ts * 1000);
  return Number.isNaN(d.getTime()) ? '-' : d.toLocaleString();
}

function fmtUsed(m: AliBalanceMember): string {
  if (!m.used_readable || m.used_gb === null) return '读数未知';
  return `${m.used_gb.toFixed(2)} GB / ${m.quota_gb.toFixed(0)} GB`;
}

/** 阿里云流量均衡：组内同一时间只跑一台，按各台当月已用流量差值轮换 */
export default function AliyunBalanceGroups() {
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [tenantId, setTenantId] = useState<number>();
  // 页面级地域：加成员弹窗的默认地域；已保存的成员按加组时存的地域执行
  const [regions, setRegions] = useState<{ value: string; label: string }[]>([]);
  const [regionId, setRegionId] = useState<string>();
  const [groups, setGroups] = useState<AliBalanceGroup[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [runs, setRuns] = useState<AliBalanceRun[]>([]);
  const [runsLoading, setRunsLoading] = useState(false);

  const [groupModalOpen, setGroupModalOpen] = useState(false);
  const [editingGroup, setEditingGroup] = useState<AliBalanceGroup | null>(null);
  const [groupSaving, setGroupSaving] = useState(false);
  const [groupForm] = Form.useForm();

  const [memberModalOpen, setMemberModalOpen] = useState(false);
  const [editingMember, setEditingMember] = useState<AliBalanceMember | null>(null);
  const [memberSaving, setMemberSaving] = useState(false);
  const [memberForm] = Form.useForm();
  const [memberTenantId, setMemberTenantId] = useState<number | undefined>(undefined);
  // 成员弹窗内地域：只影响该成员账号下的实例下拉与加成员校验
  const [memberRegions, setMemberRegions] = useState<{ value: string; label: string }[]>([]);
  const [memberRegionId, setMemberRegionId] = useState<string>();
  const [memberInstances, setMemberInstances] = useState<Instance[]>([]);
  const [memberInstancesLoading, setMemberInstancesLoading] = useState(false);

  const [manualModalOpen, setManualModalOpen] = useState(false);
  const [manualGroup, setManualGroup] = useState<AliBalanceGroup | null>(null);
  const [manualMemberId, setManualMemberId] = useState<number | null>(null);
  const [manualSaving, setManualSaving] = useState(false);
  const [manualResult, setManualResult] = useState<string | null>(null);

  const selected = groups.find((g) => g.id === selectedId) ?? null;

  useEffect(() => {
    listTenants().then((ts) => {
      const alis = ts.filter((t) => t.provider === 'aliyun');
      setTenants(alis);
      if (alis.length > 0) setTenantId(alis[0].id);
    }).catch(() => setTenants([]));
  }, []);

  const fetchRows = useCallback(async (tid: number) => {
    setLoading(true);
    try {
      setGroups(await listAliBalanceGroups(tid));
    } catch {
      message.error('查询失败');
    } finally {
      setLoading(false);
    }
  }, []);

  // 切租户时地域列表重拉、地域重置为新租户的存的地域
  useEffect(() => {
    if (tenantId === undefined) return;
    listTenantRegions(tenantId)
      .then((rs) => setRegions(rs.map((r) => ({ value: r.id, label: r.name ? `${r.name}（${r.id}）` : r.id }))))
      .catch(() => setRegions([]));
    const t = tenants.find((x) => x.id === tenantId);
    setRegionId(t?.region || undefined);
  }, [tenantId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (tenantId !== undefined) fetchRows(tenantId);
  }, [tenantId, fetchRows]);

  const fetchRuns = useCallback(async (groupId: number, tid: number) => {
    setRunsLoading(true);
    try {
      setRuns(await listAliBalanceRuns(groupId, tid));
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

  // 均衡主轮询每 60 秒一次，页面 30 秒刷新一次状态
  useEffect(() => {
    if (tenantId === undefined) return;
    if (!groups.some((g) => g.enabled)) return;
    const timer = setInterval(() => fetchRows(tenantId), 30000);
    return () => clearInterval(timer);
  }, [tenantId, groups, fetchRows]);

  const loadMemberInstances = useCallback(async (tid: number, region?: string) => {
    setMemberInstancesLoading(true);
    try {
      const res = await listInstances({ tenant_id: tid, page_size: 100, region_id: region }, '');
      setMemberInstances(res.items);
    } catch {
      setMemberInstances([]);
    } finally {
      setMemberInstancesLoading(false);
    }
  }, []);

  /** 成员弹窗内地域列表：运行时拉取；切成员账号时重置为该账号的存的地域 */
  const loadMemberRegions = useCallback(async (tid: number) => {
    const rs = await listTenantRegions(tid).catch(() => []);
    setMemberRegions(rs.map((r) => ({ value: r.id, label: r.name ? `${r.name}（${r.id}）` : r.id })));
    const t = tenants.find((x) => x.id === tid);
    const def = t?.region || undefined;
    setMemberRegionId(def);
    return def;
  }, [tenants]);

  const openCreateGroup = () => {
    if (tenantId === undefined) return;
    setEditingGroup(null);
    groupForm.resetFields();
    groupForm.setFieldsValue({ eval_period_hours: 6, diff_threshold_gb: 10, enabled: true });
    setGroupModalOpen(true);
  };

  const openEditGroup = (g: AliBalanceGroup) => {
    setEditingGroup(g);
    groupForm.resetFields();
    groupForm.setFieldsValue({
      name: g.name,
      eval_period_hours: g.eval_period_hours,
      diff_threshold_gb: g.diff_threshold_gb,
      enabled: g.enabled,
    });
    setGroupModalOpen(true);
  };

  const onGroupFinish = async (values: Record<string, unknown>) => {
    if (tenantId === undefined) return;
    setGroupSaving(true);
    try {
      if (editingGroup) {
        await updateAliBalanceGroup(editingGroup.id, {
          tenant_id: tenantId,
          name: String(values.name),
          eval_period_hours: values.eval_period_hours as number,
          diff_threshold_gb: values.diff_threshold_gb as number,
          enabled: values.enabled as boolean,
        });
        message.success('均衡组已更新');
      } else {
        await createAliBalanceGroup({
          tenant_id: tenantId,
          name: String(values.name),
          eval_period_hours: values.eval_period_hours as number,
          diff_threshold_gb: values.diff_threshold_gb as number,
          enabled: values.enabled as boolean,
        });
        message.success('均衡组已创建，先加成员再开始轮换');
      }
      setGroupModalOpen(false);
      fetchRows(tenantId);
    } finally {
      setGroupSaving(false);
    }
  };

  const doDeleteGroup = async (g: AliBalanceGroup) => {
    if (tenantId === undefined) return;
    await deleteAliBalanceGroup(g.id, tenantId);
    if (selectedId === g.id) setSelectedId(null);
    message.success('均衡组已删除，成员与评估记录一并删除，实例本身不受影响');
    fetchRows(tenantId);
  };

  const doEvaluate = async (g: AliBalanceGroup) => {
    if (tenantId === undefined) return;
    try {
      const res = await evaluateAliBalanceGroup(g.id, tenantId);
      message.success(EVAL_ACTION_TEXT[res.action] || res.action);
      fetchRows(tenantId);
      if (selectedId === g.id) fetchRuns(g.id, tenantId);
    } catch {
      /* 失败已由拦截器提示 */
    }
  };

  const doResetExhausted = async (g: AliBalanceGroup) => {
    if (tenantId === undefined) return;
    await resetAliBalanceExhausted(g.id, tenantId);
    message.success('耗尽已重置，下轮恢复评估');
    fetchRows(tenantId);
  };

  const openManualSwitch = (g: AliBalanceGroup) => {
    setManualGroup(g);
    setManualMemberId(null);
    setManualResult(null);
    setManualModalOpen(true);
  };

  const doManualSwitch = async () => {
    if (!manualGroup || tenantId === undefined) return;
    setManualSaving(true);
    try {
      const res = await manualAliBalanceSwitch(manualGroup.id, tenantId, manualMemberId);
      setManualResult(res.note);
      fetchRows(tenantId);
      if (selectedId === manualGroup.id) fetchRuns(manualGroup.id, tenantId);
    } catch {
      /* 失败已由拦截器提示，弹窗保持打开可改选目标 */
    } finally {
      setManualSaving(false);
    }
  };

  const openAddMember = () => {
    if (!selected || tenantId === undefined) return;
    setEditingMember(null);
    memberForm.resetFields();
    memberForm.setFieldsValue({
      tenant_id: tenantId, instance_id: null, position: selected.members.length, enabled: true,
      off_duty_action: 'stop',
    });
    setMemberTenantId(tenantId);
    // 成员弹窗默认用页面级地域（用户刚在工具栏选的），而非成员账号存的地域
    setMemberRegions(regions);
    setMemberRegionId(regionId);
    void loadMemberInstances(tenantId, regionId);
    setMemberModalOpen(true);
  };

  const openEditMember = (m: AliBalanceMember) => {
    setEditingMember(m);
    memberForm.resetFields();
    memberForm.setFieldsValue({
      tenant_id: m.tenant_id,
      instance_id: m.instance_id,
      position: m.position, enabled: m.enabled,
      off_duty_action: m.off_duty_action ?? 'stop',
    });
    setMemberTenantId(m.tenant_id);
    void loadMemberRegions(m.tenant_id).then((def) => {
      // 编辑不改实例/地域：显示该成员保存时的地域
      setMemberRegionId(m.region_id ?? def);
    });
    void loadMemberInstances(m.tenant_id, m.region_id ?? undefined);
    setMemberModalOpen(true);
  };

  const onMemberTenantChange = async (tid: number) => {
    setMemberTenantId(tid);
    memberForm.setFieldsValue({ instance_id: null });
    const def = await loadMemberRegions(tid);
    void loadMemberInstances(tid, def);
  };

  const onMemberRegionChange = (region: string) => {
    setMemberRegionId(region);
    memberForm.setFieldsValue({ instance_id: null });
    if (memberTenantId !== undefined) void loadMemberInstances(memberTenantId, region);
  };

  const onMemberFinish = async (values: Record<string, unknown>) => {
    if (!selected || tenantId === undefined) return;
    setMemberSaving(true);
    try {
      if (editingMember) {
        await updateAliBalanceMember(selected.id, editingMember.id, {
          tenant_id: editingMember.tenant_id,
          instance_id: editingMember.instance_id,
          position: (values.position as number | null) ?? null,
          enabled: values.enabled as boolean,
          off_duty_action: values.off_duty_action as 'stop' | 'keep_running',
        });
        message.success('成员已更新');
      } else {
        await addAliBalanceMember(selected.id, {
          tenant_id: values.tenant_id as number,
          instance_id: String(values.instance_id),
          position: (values.position as number | null) ?? null,
          enabled: values.enabled as boolean,
          region_id: memberRegionId,
          off_duty_action: values.off_duty_action as 'stop' | 'keep_running',
        });
        message.success('成员已加入均衡组');
      }
      setMemberModalOpen(false);
      fetchRows(tenantId);
    } finally {
      setMemberSaving(false);
    }
  };

  const doDeleteMember = async (m: AliBalanceMember) => {
    if (!selected || tenantId === undefined) return;
    await deleteAliBalanceMember(selected.id, m.id, tenantId);
    message.success('成员已移出均衡组，实例本身不受影响');
    fetchRows(tenantId);
  };

  const toggleMember = async (m: AliBalanceMember, enabled: boolean) => {
    if (!selected || tenantId === undefined) return;
    try {
      await updateAliBalanceMember(selected.id, m.id, {
        tenant_id: m.tenant_id,
        instance_id: m.instance_id,
        position: m.position, enabled,
        off_duty_action: m.off_duty_action ?? 'stop',
      });
      message.success(enabled ? '成员已启用' : '成员已停用（退出轮换）');
      fetchRows(tenantId);
    } catch {
      /* 失败已由拦截器提示 */
    }
  };

  const toggleGroup = async (g: AliBalanceGroup, enabled: boolean) => {
    if (tenantId === undefined) return;
    try {
      await updateAliBalanceGroup(g.id, {
        tenant_id: tenantId,
        name: g.name,
        eval_period_hours: g.eval_period_hours,
        diff_threshold_gb: g.diff_threshold_gb,
        enabled,
      });
      message.success(enabled ? '均衡组已启用' : '均衡组已停用');
      fetchRows(tenantId);
    } catch {
      /* 失败已由拦截器提示 */
    }
  };

  const groupColumns: ColumnsType<AliBalanceGroup> = [
    {
      title: '均衡组', key: 'name', width: 200,
      render: (_, g) => (
        <div>
          <div>{g.name}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>
            每 {g.eval_period_hours} 小时评估 · 差值阈值 {g.diff_threshold_gb} GB · {g.member_count} 台成员
          </div>
        </div>
      ),
    },
    {
      title: '启用', key: 'enabled', width: 80,
      render: (_, g) => <Switch checked={g.enabled} onChange={(v) => toggleGroup(g, v)} />,
    },
    {
      title: '当前在跑', key: 'running', width: 240,
      render: (_, g) => g.running_instance_id ? (
        <div>
          <div>{g.running_instance_name || g.running_instance_id}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>
            起跑 {fmtTs(g.running_since)}
          </div>
        </div>
      ) : '—',
    },
    {
      title: '下次评估', key: 'next', width: 160,
      render: (_, g) => fmtTs(g.next_eval_at),
    },
    {
      title: '阶段', key: 'phase', width: 110,
      render: (_, g) => {
        if (g.exhausted) return <Tag color="error">耗尽：{g.exhausted_reason || '无可用成员'}</Tag>;
        return <Tag color={PHASE_COLOR[g.phase] || 'default'}>{PHASE_TEXT[g.phase] || g.phase}</Tag>;
      },
    },
    {
      title: '操作', key: 'op', width: 380, fixed: 'right',
      render: (_, g) => (
        <Space wrap>
          <Button size="small" onClick={() => setSelectedId(g.id)}>成员 / 历史</Button>
          <Button size="small" onClick={() => doEvaluate(g)} disabled={!g.enabled || g.exhausted || g.member_count < 1}>
            立即评估
          </Button>
          <Button
            size="small"
            onClick={() => openManualSwitch(g)}
            disabled={!g.enabled || g.exhausted || g.member_count < 1 || g.phase === 'switching'}
          >
            手动切换
          </Button>
          {g.exhausted && <Button size="small" onClick={() => doResetExhausted(g)}>重置耗尽</Button>}
          <Button size="small" onClick={() => openEditGroup(g)}>编辑</Button>
          <Popconfirm title={`确定删除均衡组 ${g.name} 吗？成员与评估记录一并删除，实例本身不受影响。`} onConfirm={() => doDeleteGroup(g)}>
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const usedInstanceIds = new Set(groups.flatMap((g) => g.members.map((m) => m.instance_id)));
  const selectableInstances = memberInstances.filter((i) => !usedInstanceIds.has(i.id)
    || (editingMember !== null && i.id === editingMember.instance_id));

  const memberColumns: ColumnsType<AliBalanceMember> = [
    {
      title: '顺序', dataIndex: 'position', key: 'position', width: 60,
    },
    {
      title: '实例', key: 'instance', width: 260,
      render: (_, m) => (
        <div>
          <div>{m.instance_name || m.instance_id}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>{m.instance_id} · 租户 {m.tenant_id}</div>
        </div>
      ),
    },
    { title: '地域', dataIndex: 'region_id', key: 'region', width: 130, render: (v: string | null) => v || '—' },
    {
      title: '启用', key: 'enabled', width: 80,
      render: (_, m) => <Switch checked={m.enabled} onChange={(v) => toggleMember(m, v)} />,
    },
    {
      title: '当月已用流量', key: 'used', width: 180,
      render: (_, m) => (
        <div>
          <div>{fmtUsed(m)}</div>
          <div style={{ fontSize: 12, color: '#8c8c8c' }}>
            {m.used_readable ? `来源：${m.used_source === 'live' ? '最新采样' : '沿用本月旧读数'}` : '本月暂无可用读数'}
          </div>
        </div>
      ),
    },
    {
      title: '下班后', key: 'off_duty', width: 100,
      render: (_, m) => (m.off_duty_action === 'keep_running'
        ? <Tag color="blue">保持运行</Tag>
        : <Tag>停机</Tag>),
    },
    {
      title: '当前状态', key: 'status', width: 130,
      render: (_, m) => {
        if (m.over_limit) return <Tag color="error">超限暂缓</Tag>;
        if (m.is_running) return <Tag color="success">当班</Tag>;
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
          <Popconfirm title={`确定把 ${m.instance_name} 移出均衡组吗？实例本身不受影响。`} onConfirm={() => doDeleteMember(m)}>
            <Button size="small" danger>移除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const runColumns: ColumnsType<AliBalanceRun> = [
    {
      title: '评估整点', key: 'slot', width: 180,
      render: (_, r) => fmtTs(r.slot),
    },
    {
      title: '评估时在跑', key: 'running', width: 200,
      render: (_, r) => r.running_instance_id || '-',
    },
    {
      title: '切换目标', key: 'target', width: 200,
      render: (_, r) => r.target_instance_id || '-',
    },
    {
      title: '阶段', key: 'phase', width: 110,
      render: (_, r) => (
        <Tag color={RUN_PHASE_COLOR[r.phase] || 'default'}>{RUN_PHASE_TEXT[r.phase] || r.phase}</Tag>
      ),
    },
    {
      title: '说明', key: 'note', ellipsis: true,
      render: (_, r) => {
        const parts: string[] = [];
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
            流量均衡
            <Tag color={meta.color}>{meta.short}</Tag>
          </Space>
        }
        extra={<Button type="primary" disabled={tenantId === undefined} onClick={openCreateGroup}>新建均衡组</Button>}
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
        <Table<AliBalanceGroup>
          rowKey="id" columns={groupColumns} dataSource={groups} loading={loading}
          scroll={{ x: 1150 }} pagination={{ showTotal: (t) => `共 ${t} 个均衡组` }}
          rowClassName={(g) => (g.id === selectedId ? 'ant-table-row-selected' : '')}
        />
        <div style={{ fontSize: 12, color: '#8c8c8c', marginTop: 8 }}>
          组内同一时间只跑一台：每到评估整点，跑着的成员比流量最低的成员多出差值阈值、
          且已跑满最短当班 30 分钟时，先开最低流量的成员、确认运行后再停旧的，最后同步 DNS。
          流量是账号级的，组内一账号只能有一台（成员可来自不同阿里云账号）。
          在跑成员超限时由流量保护停机，均衡器只在有可用成员时换过去，没有可用成员时记耗尽并通知一次。
        </div>
      </Card>

      {selected && (
        <Card
          title={`成员：${selected.name}（每 ${selected.eval_period_hours} 小时评估）`}
          style={{ marginTop: 16 }}
          extra={<Button type="primary" size="small" onClick={openAddMember}>添加成员</Button>}
        >
          <Table<AliBalanceMember>
            rowKey="id" columns={memberColumns} dataSource={selected.members}
            pagination={false} scroll={{ x: 900 }}
          />
        </Card>
      )}

      {selected && (
        <Card title={`评估历史：${selected.name}`} style={{ marginTop: 16 }}>
          <Table<AliBalanceRun>
            rowKey="slot" columns={runColumns} dataSource={runs} loading={runsLoading}
            pagination={{ pageSize: 10, showTotal: (t) => `共 ${t} 条评估` }} scroll={{ x: 900 }}
          />
        </Card>
      )}

      {/* 新建 / 编辑均衡组 */}
      <Modal
        title={editingGroup ? `编辑均衡组：${editingGroup.name}` : '新建均衡组'}
        open={groupModalOpen}
        onCancel={() => setGroupModalOpen(false)}
        footer={null}
        width={560}
        destroyOnClose
      >
        <Form form={groupForm} layout="vertical" onFinish={onGroupFinish}>
          <Form.Item label="组名" name="name" rules={[{ required: true, message: '请输入组名' }]}>
            <Input placeholder="如：双账号均衡" />
          </Form.Item>
          <Form.Item label="评估周期" name="eval_period_hours" rules={[{ required: true }]}>
            <Select options={PERIOD_OPTIONS} />
          </Form.Item>
          <Form.Item label="差值阈值（GB）" name="diff_threshold_gb" rules={[{ required: true, message: '请填写差值阈值' }]} tooltip="跑着的成员比流量最低的成员多出这么多 GB 才换，建议 10 GB">
            <InputNumber min={0.1} max={1000} step={1} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="启用均衡" name="enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
          <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
            最短当班固定 30 分钟：刚拉起的机器至少跑满 30 分钟才允许换走。
            组内一账号只能有一台——CDT 流量是账号级的，同账号两台读同一个数，无法轮换。
          </div>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={groupSaving}>
              {editingGroup ? '保存修改' : '创建均衡组'}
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
          <Form.Item label="成员所属阿里云账号" name="tenant_id" rules={[{ required: true, message: '请选择账号' }]} tooltip="流量是账号级的，成员的已用流量就是它所属账号的池流量；组内一账号只能有一台">
            <Select
              placeholder="选择阿里云账号"
              disabled={editingMember !== null}
              onChange={onMemberTenantChange}
              options={tenants.map((t) => ({ value: t.id, label: `${t.name}（${t.region}）` }))}
            />
          </Form.Item>
          <Form.Item label="地域" tooltip="只影响该账号下的实例下拉；加成员时按此地域校验实例，保存后均衡按此地域执行">
            <Select
              placeholder="选择地域"
              value={memberRegionId}
              onChange={onMemberRegionChange}
              disabled={editingMember !== null}
              options={memberRegions}
              showSearch
              optionFilterProp="label"
            />
          </Form.Item>
          <Form.Item label="实例" name="instance_id" rules={[{ required: true, message: '请选择实例' }]}>
            <Select
              placeholder={memberTenantId ? '选择要加入均衡组的实例' : '请先选择账号'}
              showSearch
              optionFilterProp="label"
              disabled={editingMember !== null || memberTenantId === undefined}
              loading={memberInstancesLoading}
              options={selectableInstances.map((i) => ({ value: i.id, label: `${i.name}（${i.id}）` }))}
            />
          </Form.Item>
          <Form.Item label="顺序" name="position" tooltip="流量相同时按此顺序优先，数字小的优先">
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="下班后" name="off_duty_action" tooltip="被换下来之后怎么处理：停机，或保持运行不动它（流量保护超限时照样停机）">
            <Select options={OFF_DUTY_OPTIONS} />
          </Form.Item>
          <Form.Item label="启用成员" name="enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
          <div style={{ fontSize: 12, color: '#8c8c8c', marginBottom: 16 }}>
            一台实例最多只属于一个流程：已在单机保活、换班组或另一个均衡组里的实例不能加入。
            同一组内一账号只能有一台。
          </div>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={memberSaving}>
              {editingMember ? '保存修改' : '加入均衡组'}
            </Button>
          </Form.Item>
        </Form>
      </Modal>

      {/* 手动切换 */}
      <Modal
        title={`手动切换：${manualGroup?.name ?? ''}`}
        open={manualModalOpen}
        onCancel={() => setManualModalOpen(false)}
        footer={null}
        width={560}
        destroyOnClose
      >
        <div style={{ marginBottom: 16 }}>
          将跳过差值阈值与最短当班（30 分钟）判定，立即切换。
          先拉起目标成员、确认运行后同步 DNS，再按各成员的「下班后」设置处理其余成员
          （停机 / 保持运行）。
        </div>
        <Form layout="vertical">
          <Form.Item label="目标成员" tooltip="不指定时切到用量最少的可用成员；当班已是最少时不切换并报错">
            <Select
              placeholder="不指定（切到用量最少的可用成员）"
              allowClear
              value={manualMemberId}
              onChange={(v) => setManualMemberId(v ?? null)}
              disabled={manualResult !== null}
              options={(manualGroup?.members ?? [])
                .filter((m) => m.enabled)
                .map((m) => ({
                  value: m.id,
                  label: `${m.instance_name || m.instance_id}（${fmtUsed(m)}）${m.is_running ? ' · 当班' : ''}`,
                }))}
            />
          </Form.Item>
          {manualResult !== null && (
            <div style={{ marginBottom: 16 }}>{manualResult}</div>
          )}
          <Form.Item>
            {manualResult === null ? (
              <Button type="primary" block loading={manualSaving} onClick={doManualSwitch}>
                确认手动切换
              </Button>
            ) : (
              <Button type="primary" block onClick={() => setManualModalOpen(false)}>
                关闭
              </Button>
            )}
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
