import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import { Link, useNavigate } from 'react-router-dom';
import TerminateInstanceModal from '../components/TerminateInstanceModal';
import {
  DeleteOutlined,
  EditOutlined,
  EyeOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  SearchOutlined,
  SettingOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import type { Instance, InstanceStatus } from '../types';
import { getShapes, type Shape as ShapeMeta } from '../api/meta';
import { listTenants, listTenantRegions, type CloudRegion, type TenantOption } from '../api/tenants';
import { getProviderMeta } from '../providers/registry';
import {
  changeShape,
  listInstances,
  powerInstance,
  renameInstance,
  terminateInstance,
  type PowerOp,
} from '../api/instances';
import {
  createAliInstance,
  listAliInstanceTypes,
  listAliPublicImages,
  listAliSecurityGroups,
  listAliVSwitches,
} from '../api/aliyun';

const { Text } = Typography;

/** 实例状态标签颜色 */
const STATUS_COLOR: Record<InstanceStatus, string> = {
  RUNNING: 'success',
  STOPPED: 'error',
  STARTING: 'processing',
  STOPPING: 'warning',
  TERMINATED: 'default',
};

const STATUS_TEXT: Record<InstanceStatus, string> = {
  RUNNING: '运行中',
  STOPPED: '已停止',
  STARTING: '启动中',
  STOPPING: '停止中',
  TERMINATED: '已终止',
};

const POWER_LABEL: Record<PowerOp, string> = { start: '启动', stop: '停止', reboot: '重启' };

/** 实例管理页：实例表格 + 真实电源操作/改名/终止 + 详情抽屉 */
export default function Instances() {
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [tenantId, setTenantId] = useState<number>();
  const [list, setList] = useState<Instance[]>([]);
  const [loading, setLoading] = useState(false);
  const [tenantsLoaded, setTenantsLoaded] = useState(false);
  const [keyword, setKeyword] = useState('');
  const [statusFilter, setStatusFilter] = useState<InstanceStatus>();
  // 阿里云地域选择（租户默认地域为初始值）
  const [regionId, setRegionId] = useState<string>();
  const [regionOptions, setRegionOptions] = useState<CloudRegion[]>([]);
  const [regionLoading, setRegionLoading] = useState(false);
  const [selectedKeys, setSelectedKeys] = useState<React.Key[]>([]);
  /** 正在执行操作的实例 id 集合：加载态按实例区分，不再全表共用一个布尔值 */
  const [opLoadingIds, setOpLoadingIds] = useState<ReadonlySet<string>>(new Set());
  /** 批量操作进行中的动作（仅批量按钮用，行内按钮只看实例 id） */
  const [batchOp, setBatchOp] = useState<PowerOp | null>(null);
  const isOpLoading = (id: string) => opLoadingIds.has(id);
  const markOpLoading = (ids: React.Key[], on: boolean) =>
    setOpLoadingIds((prev) => {
      const next = new Set(prev);
      for (const id of ids) {
        if (on) next.add(String(id));
        else next.delete(String(id));
      }
      return next;
    });
  const [terminateTarget, setTerminateTarget] = useState<Instance | null>(null);
  // 阿里云新建实例（按量付费）
  const [createOpen, setCreateOpen] = useState(false);
  const [createLoading, setCreateLoading] = useState(false);
  const [createDataLoading, setCreateDataLoading] = useState(false);
  // 级联数据缓存：tenant:region -> 已映射的下拉选项，二次打开直接秒出
  const createCascadeCache = useRef<Record<string, {
    zones: { value: string; label: string }[];
    types: { value: string; label: string }[];
    images: { value: string; label: string }[];
    vswitches: { value: string; label: string }[];
    sgs: { value: string; label: string }[];
  }>>({});
  const [createForm] = Form.useForm();
  const [createZones, setCreateZones] = useState<{ value: string; label: string }[]>([]);
  const [createTypes, setCreateTypes] = useState<{ value: string; label: string }[]>([]);
  const [createImages, setCreateImages] = useState<{ value: string; label: string }[]>([]);
  const [createVswitches, setCreateVswitches] = useState<{ value: string; label: string }[]>([]);
  const [createSgs, setCreateSgs] = useState<{ value: string; label: string }[]>([]);
  const isAliyunTenant = tenants.find((t) => t.id === tenantId)?.provider === 'aliyun';
  const navigate = useNavigate();

  /** 打开详情（整页；阿里云须把当前浏览地域带过去，否则详情只查租户默认地域会 3404） */
  const openDetail = (record: Instance) => {
    if (tenantId === undefined) return;
    const provider = record.provider || 'oci';
    const region = regionId || tenants.find((t) => t.id === tenantId)?.region || '';
    navigate(`/instances/${encodeURIComponent(record.id)}?tenant_id=${tenantId}&provider=${provider}${region ? `&region=${encodeURIComponent(region)}` : ''}`);
  };

  // 改名弹窗
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameTarget, setRenameTarget] = useState<Instance | null>(null);
  const [newName, setNewName] = useState('');
  const [renameLoading, setRenameLoading] = useState(false);

  // 改 Shape 弹窗
  const [shapeOpen, setShapeOpen] = useState(false);
  const [shapeTarget, setShapeTarget] = useState<Instance | null>(null);
  const [shapeForm] = Form.useForm();
  const [shapeLoading, setShapeLoading] = useState(false);
  const shapeValue = Form.useWatch('shape', shapeForm);
  const isFlexShape = (shapeValue ?? '').includes('Flex');
  // 改 Shape 可选列表：实时从 OCI 拉取（非写死）
  const [shapeOptions, setShapeOptions] = useState<ShapeMeta[]>([]);
  const [shapeOptionsLoading, setShapeOptionsLoading] = useState(false);

  /** 加载租户列表，默认选中第一个 */
  useEffect(() => {
    listTenants()
      .then((ts) => {
        setTenants(ts);
        if (ts.length > 0) setTenantId(ts[0].id);
      })
      .catch(() => message.error('租户列表加载失败'))
      .finally(() => setTenantsLoaded(true));
  }, []);

  /** 按租户拉取实例列表（regionId 仅阿里云有效，不传则用租户默认地域） */
  const fetchInstances = useCallback(async (tid: number, tname: string, region?: string) => {
    setLoading(true);
    try {
      // 个人面板实例数有限，一次拉 200 条，前端做筛选
      const { items } = await listInstances({ tenant_id: tid, page_size: 200, region_id: region }, tname);
      setList(items);
    } catch {
      setList([]);
    } finally {
      setLoading(false);
    }
  }, []);

  const refresh = useCallback(() => {
    if (tenantId === undefined) return;
    const t = tenants.find((x) => x.id === tenantId);
    fetchInstances(tenantId, t?.name ?? '', t?.provider === 'aliyun' ? regionId : undefined);
    setSelectedKeys([]);
  }, [tenantId, tenants, fetchInstances, regionId]);

  /** 租户切换：阿里云租户拉取地域列表并默认选中租户地域 */
  useEffect(() => {
    if (tenantId === undefined) return;
    const t = tenants.find((x) => x.id === tenantId);
    setSelectedKeys([]);
    if (t?.provider === 'aliyun') {
      setRegionLoading(true);
      listTenantRegions(tenantId)
        .then((rs) => {
          setRegionOptions(rs);
          const def = t.region || rs[0]?.id;
          setRegionId(def);
          fetchInstances(tenantId, t.name, def);
        })
        .catch(() => {
          setRegionOptions([]);
          fetchInstances(tenantId, t.name, t.region || undefined);
        })
        .finally(() => setRegionLoading(false));
    } else {
      setRegionOptions([]);
      setRegionId(undefined);
      fetchInstances(tenantId, t?.name ?? '');
    }
  }, [tenantId, tenants, fetchInstances]);

  const filtered = useMemo(
    () =>
      list.filter(
        (i) =>
          (!keyword || i.name.includes(keyword) || i.publicIp.includes(keyword)) &&
          (!statusFilter || i.status === statusFilter),
      ),
    [list, keyword, statusFilter],
  );

  /** 电源操作（真实接口，支持批量） */
  const powerOp = async (ids: React.Key[], action: PowerOp, batch = false) => {
    if (tenantId === undefined) return;
    markOpLoading(ids, true);
    if (batch) setBatchOp(action);
    let okCount = 0;
    try {
      for (const id of ids) {
        try {
          await powerInstance(tenantId, String(id), action, regionId || tenants.find((t) => t.id === tenantId)?.region);
          okCount++;
        } catch {
          /* 单台失败已由拦截器提示，继续处理其余 */
        }
      }
      const fail = ids.length - okCount;
      if (fail === 0) message.success(`${POWER_LABEL[action]}指令已发送（${okCount} 台）`);
      else message.warning(`${POWER_LABEL[action]}完成：${okCount} 成功 / ${fail} 失败`);
    } finally {
      markOpLoading(ids, false);
      if (batch) setBatchOp(null);
      refresh();
    }
  };

  /** 终止实例（确认弹窗里选择是否连带删除引导卷） */
  const terminate = async (id: string, deleteBootVolume: boolean) => {
    if (tenantId === undefined) return;
    markOpLoading([id], true);
    try {
      await terminateInstance(tenantId, id, !deleteBootVolume);
      message.success(deleteBootVolume ? '终止指令已发送，引导卷将一并删除' : '终止指令已发送，引导卷已保留');
      setTerminateTarget(null);
    } finally {
      markOpLoading([id], false);
      refresh();
    }
  };



  /** 改名提交 */
  const submitRename = async () => {
    if (!renameTarget || tenantId === undefined) return;
    const name = newName.trim();
    if (!name) {
      message.warning('请输入新的实例名称');
      return;
    }
    setRenameLoading(true);
    try {
      await renameInstance(tenantId, renameTarget.id, name);
      message.success('实例名称已更新');
      setRenameOpen(false);
      refresh();
    } finally {
      setRenameLoading(false);
    }
  };

  /** 打开改 Shape 弹窗：实时拉取该租户可用 Shape */
  const openShape = (record: Instance) => {
    setShapeTarget(record);
    shapeForm.setFieldsValue({ shape: record.shape, ocpus: undefined, memory_in_gbs: undefined });
    setShapeOpen(true);
    if (tenantId === undefined) return;
    setShapeOptionsLoading(true);
    getShapes(tenantId)
      .then(setShapeOptions)
      .catch(() => message.error('Shape 列表加载失败，请检查租户连通性'))
      .finally(() => setShapeOptionsLoading(false));
  };

  /** 改 Shape 提交 */
  const submitShape = async () => {
    if (!shapeTarget || tenantId === undefined) return;
    try {
      const values = await shapeForm.validateFields();
      setShapeLoading(true);
      await changeShape(tenantId, shapeTarget.id, {
        shape: values.shape,
        ocpus: values.ocpus ?? null,
        memory_in_gbs: values.memory_in_gbs ?? null,
      });
      message.success('Shape 已更新，实例启动后生效');
      setShapeOpen(false);
      refresh();
    } finally {
      setShapeLoading(false);
    }
  };

  /** 打开新建实例弹窗：先开弹窗，级联数据后台加载（避免等 4 个接口才出弹窗） */
  const openCreate = () => {
    if (tenantId === undefined || !isAliyunTenant) return;
    createForm.resetFields();
    const region = regionId || tenants.find((t) => t.id === tenantId)?.region || '';
    createForm.setFieldsValue({
      region_id: region, system_disk_category: 'cloud_essd', system_disk_size: 40, bandwidth_out: 5,
    });
    setCreateOpen(true);
    loadCreateCascade(tenantId, region);
  };

  /** 按地域拉取新建实例的级联数据：逐个先回先填 + 缓存，二次打开秒出 */
  const loadCreateCascade = (tid: number, region: string) => {
    const key = `${tid}:${region}`;
    const cached = createCascadeCache.current[key];
    if (cached) {
      setCreateZones(cached.zones);
      setCreateTypes(cached.types);
      setCreateImages(cached.images);
      setCreateVswitches(cached.vswitches);
      setCreateSgs(cached.sgs);
      return;
    }
    setCreateDataLoading(true);
    const pTypes = listAliInstanceTypes(tid, '', region).then((types) => {
      const m = types.slice(0, 300).map((t) => ({ value: t.id, label: `${t.id}（${t.cpu}C/${t.memory_gb}G）` }));
      setCreateTypes(m);
      return m;
    });
    const pImages = listAliPublicImages(tid, 'linux', region).then((imgs) => {
      const m = imgs.map((i) => ({ value: i.id, label: `${i.name.slice(0, 45)} [${i.architecture}]` }));
      setCreateImages(m);
      return m;
    });
    const pVsw = listAliVSwitches(tid, '', region).then((vsws) => {
      const m = vsws.map((v) => ({ value: v.id, label: `${v.name}（${v.zone_id}）` }));
      const z = [...new Set(vsws.map((v) => v.zone_id).filter(Boolean))].map((zz) => ({ value: zz, label: zz }));
      setCreateVswitches(m);
      setCreateZones(z);
      return { vswitches: m, zones: z };
    });
    const pSgs = listAliSecurityGroups(tid, region || undefined).then((sgs) => {
      const m = sgs.map((g) => ({ value: g.id, label: `${g.name}（${g.id}）` }));
      setCreateSgs(m);
      return m;
    });
    Promise.all([pTypes, pImages, pVsw, pSgs])
      .then(([types, images, vsw, sgs]) => {
        createCascadeCache.current[key] = { types, images, vswitches: vsw.vswitches, zones: vsw.zones, sgs };
      })
      .catch(() => message.error('拉取基础数据失败'))
      .finally(() => setCreateDataLoading(false));
  };

  /** 新建实例弹窗内切换地域：级联数据按新地域重拉 */
  const onCreateRegionChange = (region: string) => {
    if (tenantId === undefined) return;
    createForm.setFieldsValue({ zone_id: undefined, instance_type: undefined, image_id: undefined, vswitch_id: undefined, security_group_id: undefined });
    loadCreateCascade(tenantId, region);
  };

  const onCreateZoneChange = async (zoneId: string) => {
    if (tenantId === undefined) return;
    createForm.setFieldsValue({ vswitch_id: undefined });
    try {
      const vsws = await listAliVSwitches(tenantId, zoneId, createForm.getFieldValue('region_id'));
      setCreateVswitches(vsws.map((v) => ({ value: v.id, label: `${v.name}（${v.cidr}）` })));
    } catch { /* 忽略 */ }
  };

  /** 新建实例提交 */
  const submitCreate = async () => {
    if (tenantId === undefined) return;
    try {
      const v = await createForm.validateFields();
      setCreateLoading(true);
      const r = await createAliInstance(tenantId, {
        region_id: v.region_id,
        zone_id: v.zone_id || '',
        image_id: v.image_id,
        instance_type: v.instance_type,
        vswitch_id: v.vswitch_id,
        security_group_id: v.security_group_id,
        instance_name: v.instance_name || 'panel-instance',
        system_disk_category: v.system_disk_category || 'cloud_essd',
        system_disk_size: Number(v.system_disk_size || 40),
        bandwidth_out: Number(v.bandwidth_out || 5),
        password: v.password,
      });
      message.success(`实例已创建：${r.instance_ids.join('、')}`);
      setCreateOpen(false);
      refresh();
    } finally {
      setCreateLoading(false);
    }
  };

  const columns: ColumnsType<Instance> = [
    {
      title: '实例名称',
      dataIndex: 'name',
      key: 'name',
      width: 150,
      render: (v: string, record) => (
        <a onClick={() => openDetail(record)}>{v}</a>
      ),
    },
    {
      title: '实例 ID',
      dataIndex: 'ocid',
      key: 'ocid',
      render: (v: string) => (
        <Text copyable style={{ maxWidth: 200 }} ellipsis>
          {v}
        </Text>
      ),
    },
    { title: '租户', dataIndex: 'tenant', key: 'tenant', width: 120 },
    {
      title: '云厂商',
      dataIndex: 'provider',
      key: 'provider',
      width: 90,
      render: (v: string | undefined) => {
        const meta = getProviderMeta(v);
        return <Tag color={meta.color}>{meta.short}</Tag>;
      },
    },
    { title: '可用区/域', dataIndex: 'ad', key: 'ad', width: 160 },
    { title: '规格', dataIndex: 'shape', key: 'shape', width: 170 },
    {
      title: '配置',
      key: 'spec',
      width: 110,
      render: (_, r) =>
        r.ocpus > 0 && r.memoryGb > 0 ? (
          <Text strong>{`${r.ocpus}C / ${r.memoryGb}G`}</Text>
        ) : (
          <Text type="secondary">-</Text>
        ),
    },
    {
      title: '磁盘',
      key: 'disk',
      width: 90,
      render: (_, r) =>
        r.diskGb > 0 ? (
          <Text>{`${r.diskGb} GB`}</Text>
        ) : (
          <Text type="secondary">-</Text>
        ),
    },
    { title: '公网 IP', dataIndex: 'publicIp', key: 'publicIp', width: 130 },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 100,
      render: (v: InstanceStatus) => <Tag color={STATUS_COLOR[v]}>{STATUS_TEXT[v]}</Tag>,
    },
    {
      title: '操作',
      key: 'action',
      width: 280,
      fixed: 'right',
      render: (_, record) => (
        <Space size="small">
          <Tooltip title="详情">
            <Button type="text" size="small" icon={<EyeOutlined />} onClick={() => openDetail(record)} />
          </Tooltip>
          <Tooltip title="启动">
            <Button type="text" size="small" icon={<PlayCircleOutlined />} loading={isOpLoading(record.id)} onClick={() => powerOp([record.id], 'start')} />
          </Tooltip>
          <Tooltip title="停止">
            <Button type="text" size="small" icon={<PauseCircleOutlined />} loading={isOpLoading(record.id)} onClick={() => powerOp([record.id], 'stop')} />
          </Tooltip>
          <Tooltip title="重启">
            <Button type="text" size="small" icon={<ReloadOutlined />} loading={isOpLoading(record.id)} onClick={() => powerOp([record.id], 'reboot')} />
          </Tooltip>
          <Tooltip title="改名">
            <Button
              type="text"
              size="small"
              icon={<EditOutlined />}
              onClick={() => {
                setRenameTarget(record);
                setNewName(record.name);
                setRenameOpen(true);
              }}
            />
          </Tooltip>
          <Tooltip title="改配置（Shape）">
            {(record.provider || 'oci') === 'oci' && (
              <Button type="text" size="small" icon={<SettingOutlined />} onClick={() => openShape(record)} />
            )}
          </Tooltip>
          <Tooltip title="终止实例">
            <Button type="text" size="small" danger icon={<DeleteOutlined />} loading={isOpLoading(record.id)} onClick={() => setTerminateTarget(record)} />
          </Tooltip>
        </Space>
      ),
    },
  ];

  if (tenantsLoaded && tenants.length === 0) {
    return (
      <Card title="实例管理">
        <Empty description="还没有租户，请先添加 OCI 租户">
          <Link to="/tenants">
            <Button type="primary">去添加租户</Button>
          </Link>
        </Empty>
      </Card>
    );
  }

  return (
    <Card
      title="实例管理"
      extra={
        <Space>
          {isAliyunTenant && (
            <Button type="primary" onClick={openCreate}>
              新建实例
            </Button>
          )}
          <Button onClick={refresh} loading={loading}>
            刷新
          </Button>
        </Space>
      }
    >
      <Space style={{ marginBottom: 16 }} wrap>
        <Select
          placeholder="选择租户"
          style={{ width: 200 }}
          value={tenantId}
          onChange={setTenantId}
          options={tenants.map((t) => ({ value: t.id, label: `${t.name}（${t.region}）` }))}
        />
        {tenants.find((t) => t.id === tenantId)?.provider === 'aliyun' && (
          <Select
            placeholder="选择地域"
            style={{ width: 220 }}
            value={regionId}
            loading={regionLoading}
            onChange={(v) => {
              setRegionId(v);
              const t = tenants.find((x) => x.id === tenantId);
              if (tenantId !== undefined) fetchInstances(tenantId, t?.name ?? '', v);
              setSelectedKeys([]);
            }}
            options={regionOptions.map((r) => ({ value: r.id, label: r.name ? `${r.name}（${r.id}）` : r.id }))}
          />
        )}
        <Input
          placeholder="搜索名称 / 公网 IP"
          prefix={<SearchOutlined />}
          allowClear
          style={{ width: 240 }}
          value={keyword}
          onChange={(e) => setKeyword(e.target.value)}
        />
        <Select
          placeholder="状态筛选"
          allowClear
          style={{ width: 140 }}
          value={statusFilter}
          onChange={setStatusFilter}
          options={Object.entries(STATUS_TEXT).map(([value, label]) => ({ value, label }))}
        />
        <Button disabled={!selectedKeys.length} loading={batchOp === 'start'} onClick={() => powerOp(selectedKeys, 'start', true)}>
          批量启动
        </Button>
        <Button disabled={!selectedKeys.length} loading={batchOp === 'stop'} onClick={() => powerOp(selectedKeys, 'stop', true)}>
          批量停止
        </Button>
        <Button disabled={!selectedKeys.length} loading={batchOp === 'reboot'} onClick={() => powerOp(selectedKeys, 'reboot', true)}>
          批量重启
        </Button>
      </Space>
      <Table<Instance>
        rowKey="id"
        columns={columns}
        dataSource={filtered}
        loading={loading}
        scroll={{ x: 1600 }}
        rowSelection={{ selectedRowKeys: selectedKeys, onChange: setSelectedKeys }}
        pagination={{ showSizeChanger: true, showTotal: (t) => `共 ${t} 台` }}
      />

      {/* 实例详情弹窗 */}


      {/* 改名弹窗 */}
      <Modal
        title={`修改实例名称`}
        open={renameOpen}
        onCancel={() => setRenameOpen(false)}
        onOk={submitRename}
        confirmLoading={renameLoading}
        destroyOnClose
      >
        <Input value={newName} onChange={(e) => setNewName(e.target.value)} placeholder="输入新的实例显示名" maxLength={255} />
      </Modal>

      {/* 终止实例确认弹窗 */}
      <TerminateInstanceModal
        open={terminateTarget !== null}
        instanceName={terminateTarget?.name}
        confirmLoading={terminateTarget ? isOpLoading(terminateTarget.id) : false}
        onCancel={() => setTerminateTarget(null)}
        onConfirm={(deleteBootVolume) => terminateTarget && terminate(terminateTarget.id, deleteBootVolume)}
      />

      {/* 改 Shape 弹窗 */}
      <Modal
        title={`更改实例配置${shapeTarget ? `（${shapeTarget.name}）` : ''}`}
        open={shapeOpen}
        onCancel={() => setShapeOpen(false)}
        onOk={submitShape}
        confirmLoading={shapeLoading}
        destroyOnClose
        width={520}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="实例必须处于关机状态才能更改 Shape"
          description="如果实例正在运行，请先执行「停止」操作。更改后下次启动生效。"
        />
        <Form form={shapeForm} layout="vertical" preserve={false}>
          <Form.Item name="shape" label="目标 Shape" rules={[{ required: true, message: '请选择 Shape' }]}>
            <Select
              loading={shapeOptionsLoading}
              showSearch
              optionFilterProp="label"
              placeholder="从 OCI 实时获取"
              options={shapeOptions.map((s) => ({
                value: s.shape,
                label: s.is_flex && s.ocpus ? `${s.shape}（${s.ocpus} OCPU / ${s.memory_in_gbs} GB）` : s.shape,
              }))}
            />
          </Form.Item>
          {isFlexShape && (
            <>
              <Form.Item name="ocpus" label="OCPU 数" rules={[{ required: true, message: 'Flex 机型必填' }]}>
                <InputNumber min={1} max={64} style={{ width: '100%' }} placeholder="如：4" />
              </Form.Item>
              <Form.Item name="memory_in_gbs" label="内存（GB）" rules={[{ required: true, message: 'Flex 机型必填' }]}>
                <InputNumber min={1} max={1024} style={{ width: '100%' }} placeholder="如：24" />
              </Form.Item>
            </>
          )}
        </Form>
      </Modal>

      {/* 阿里云新建实例弹窗（按量付费） */}
      <Modal
        title="新建实例（按量付费）"
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        onOk={submitCreate}
        confirmLoading={createLoading}
        destroyOnClose
        width={640}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="按量付费实例将产生费用"
          description="创建后按实际使用时长计费，不用时请及时释放或关机。"
        />
        <Form form={createForm} layout="vertical" preserve={false}>
          <Form.Item label="地域" name="region_id" rules={[{ required: true }]}>
            <Select
              options={regionOptions.map((r) => ({ value: r.id, label: r.name ? `${r.name}（${r.id}）` : r.id }))}
              showSearch
              optionFilterProp="label"
              onChange={onCreateRegionChange}
            />
          </Form.Item>
          <Space style={{ display: 'flex' }}>
            <Form.Item label="可用区" name="zone_id" style={{ flex: 1 }}>
              <Select options={createZones} onChange={onCreateZoneChange} allowClear placeholder="不选则自动分配" />
            </Form.Item>
            <Form.Item label="实例规格" name="instance_type" rules={[{ required: true }]} style={{ flex: 2 }}>
              <Select options={createTypes} loading={createDataLoading} showSearch optionFilterProp="label" placeholder="如 ecs.g8i.large" />
            </Form.Item>
          </Space>
          <Form.Item label="镜像" name="image_id" rules={[{ required: true }]}>
            <Select options={createImages} loading={createDataLoading} showSearch optionFilterProp="label" placeholder="选择系统镜像" />
          </Form.Item>
          <Space style={{ display: 'flex' }}>
            <Form.Item label="交换机" name="vswitch_id" rules={[{ required: true }]} style={{ flex: 1 }}>
              <Select options={createVswitches} loading={createDataLoading} showSearch optionFilterProp="label" placeholder="选择交换机" />
            </Form.Item>
            <Form.Item label="安全组" name="security_group_id" rules={[{ required: true }]} style={{ flex: 1 }}>
              <Select options={createSgs} loading={createDataLoading} showSearch optionFilterProp="label" placeholder="选择安全组" />
            </Form.Item>
          </Space>
          <Space style={{ display: 'flex' }}>
            <Form.Item label="系统盘类型" name="system_disk_category" style={{ flex: 1 }}>
              <Select
                options={[
                  { value: 'cloud_essd', label: 'ESSD 云盘' },
                  { value: 'cloud_ssd', label: 'SSD 云盘' },
                  { value: 'cloud_efficiency', label: '高效云盘' },
                ]}
              />
            </Form.Item>
            <Form.Item label="系统盘大小(GB)" name="system_disk_size" style={{ flex: 1 }}>
              <InputNumber min={20} max={500} style={{ width: '100%' }} />
            </Form.Item>
            <Form.Item label="公网带宽(Mbps)" name="bandwidth_out" style={{ flex: 1 }}>
              <InputNumber min={0} max={100} style={{ width: '100%' }} />
            </Form.Item>
          </Space>
          <Space style={{ display: 'flex' }}>
            <Form.Item label="实例名称" name="instance_name" style={{ flex: 1 }}>
              <Input placeholder="默认 panel-instance" maxLength={128} />
            </Form.Item>
            <Form.Item
              label="登录密码"
              name="password"
              rules={[{ required: true, message: '请输入登录密码' }]}
              style={{ flex: 1 }}
              extra="8-30 位，须含大写/小写/数字/特殊字符中至少 3 种"
            >
              <Input.Password placeholder="实例 root 登录密码" autoComplete="new-password" />
            </Form.Item>
          </Space>
        </Form>
      </Modal>
    </Card>
  );
}
