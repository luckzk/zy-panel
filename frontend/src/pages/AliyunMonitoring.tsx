import { useCallback, useEffect, useMemo, useState } from 'react';
import { Alert, Button, Card, Col, Empty, InputNumber, Progress, Row, Select, Space, Spin, Statistic, Switch, Table, Tag, message } from 'antd';
import { ArrowDownOutlined, ArrowUpOutlined, ReloadOutlined } from '@ant-design/icons';
import type { EChartsOption } from 'echarts';
import Chart from '../components/Chart';
import { listTenants, listTenantRegions, type TenantOption } from '../api/tenants';
import { getAliCdtProtection, getAliCdtTraffic, getAliMonitoringOverview, setAliCdtThreshold, type AliCdtProtection, type AliCdtProtectionInstance, type AliCdtTraffic, type AliMonitoringOverview } from '../api/aliyun';

const HOURS_OPTIONS = [
  { label: '近 1 小时', value: 1 },
  { label: '近 6 小时', value: 6 },
  { label: '近 24 小时', value: 24 },
];

const BPS_TO_MBPS = 1 / 1_000_000;

const fmtTime = (t: string) => new Date(t).toLocaleString('zh-CN', { hour12: false });

/** 按 time 字符串对齐求和：返回 [时间, x轴标签, 聚合值] */
function aggregate(
  seriesList: { points: { time: string; value: number }[] }[],
): { times: string[]; values: number[] } {
  const map = new Map<string, number>();
  for (const s of seriesList) {
    for (const p of s.points) {
      map.set(p.time, (map.get(p.time) ?? 0) + p.value);
    }
  }
  const times = [...map.keys()].sort();
  return { times, values: times.map((t) => map.get(t) ?? 0) };
}

/** 阿里云全局流量监控：多实例公网带宽聚合 + CPU 曲线 */
export default function AliyunMonitoring() {
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [tenantId, setTenantId] = useState<number>();
  const [regions, setRegions] = useState<{ label: string; value: string }[]>([]);
  const [regionId, setRegionId] = useState<string>();
  const [hours, setHours] = useState(6);
  const [data, setData] = useState<AliMonitoringOverview | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [cdt, setCdt] = useState<AliCdtTraffic | null>(null);
  const [cdtLoading, setCdtLoading] = useState(false);
  const [cdtError, setCdtError] = useState('');
  const [protection, setProtection] = useState<AliCdtProtection | null>(null);
  const [protectionLoading, setProtectionLoading] = useState(false);
  const [protectionError, setProtectionError] = useState('');
  const [thresholdDrafts, setThresholdDrafts] = useState<Record<string, number>>({});
  const [savingId, setSavingId] = useState<string | null>(null);

  // 阿里云租户列表
  useEffect(() => {
    listTenants()
      .then((ts) => {
        const ali = ts.filter((t) => t.provider === 'aliyun');
        setTenants(ali);
        if (ali.length > 0) setTenantId(ali[0].id);
      })
      .catch(() => setTenants([]));
  }, []);

  // 租户变化 -> 地域列表
  useEffect(() => {
    if (!tenantId) return;
    listTenantRegions(tenantId)
      .then((rs) => setRegions(rs.map((r) => ({ label: `${r.name}（${r.id}）`, value: r.id }))))
      .catch(() => setRegions([]));
  }, [tenantId]);

  const fetchData = useCallback(async () => {
    if (!tenantId) return;
    setLoading(true);
    try {
      const d = await getAliMonitoringOverview(tenantId, regionId, hours);
      setData(d);
      setSelectedIds(d.instances.map((i) => i.instance_id));
    } catch {
      setData(null);
      setSelectedIds([]);
    } finally {
      setLoading(false);
    }
  }, [tenantId, regionId, hours]);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  // CDT 流量（定时采样最新值，与 CMS 曲线独立加载，失败不挡主视图）
  // 流量包按地域分池（中国内地 20GB / 非中国内地 200GB），切地域要重拉。
  const fetchCdt = useCallback(async () => {
    if (!tenantId) return;
    setCdtLoading(true);
    try {
      setCdt(await getAliCdtTraffic(tenantId, regionId));
      setCdtError('');
    } catch {
      setCdt(null);
      setCdtError('CDT 流量请求失败，请稍后重试');
    } finally {
      setCdtLoading(false);
    }
  }, [tenantId, regionId]);

  useEffect(() => {
    fetchCdt();
  }, [fetchCdt]);

  // CDT 流量保护：每实例阈值 + 超限标记（与采样卡片独立加载，失败不挡主视图）
  // 实例列表与配额都按所选地域，切地域要重拉，否则保护表一直是默认地域的实例。
  const fetchProtection = useCallback(async () => {
    if (!tenantId) return;
    setProtectionLoading(true);
    try {
      const p = await getAliCdtProtection(tenantId, regionId);
      setProtection(p);
      setProtectionError('');
      setThresholdDrafts(Object.fromEntries(p.instances.map((i) => [i.instance_id, i.threshold_gb])));
    } catch {
      setProtection(null);
      setProtectionError('CDT 流量保护状态请求失败，请稍后重试');
    } finally {
      setProtectionLoading(false);
    }
  }, [tenantId, regionId]);

  useEffect(() => {
    fetchProtection();
  }, [fetchProtection]);

  const saveThreshold = async (instanceId: string, patch: { threshold_gb?: number | null; reset_threshold?: boolean; enabled?: boolean }) => {
    if (!tenantId) return;
    setSavingId(instanceId);
    try {
      await setAliCdtThreshold(tenantId, instanceId, patch, regionId);
      message.success('已保存，下轮保护检查（5 分钟内）起按新阈值判定');
      await fetchProtection();
    } finally {
      setSavingId(null);
    }
  };

  const onSaveThreshold = (r: AliCdtProtectionInstance) => {
    const quota = protection?.quota_gb ?? 0;
    const v = thresholdDrafts[r.instance_id] ?? r.threshold_gb;
    if (!(v > 0 && v <= quota)) {
      message.warning(`阈值须在 (0, ${quota}] GB 之间`);
      return;
    }
    void saveThreshold(r.instance_id, { threshold_gb: v });
  };

  const protectionColumns = [
    {
      title: '实例', key: 'instance',
      render: (_: unknown, r: AliCdtProtectionInstance) => (
        <div>
          <div>{r.instance_name}</div>
          <div style={{ fontSize: 12, color: 'rgba(0,0,0,0.45)' }}>{r.instance_id}</div>
        </div>
      ),
    },
    {
      title: '状态', dataIndex: 'status', key: 'status', width: 100,
      render: (s: string) => (
        <Tag color={s === 'RUNNING' ? 'green' : s === 'STOPPED' ? 'default' : 'blue'}>{s}</Tag>
      ),
    },
    {
      title: '阈值（GB）', key: 'threshold', width: 300,
      render: (_: unknown, r: AliCdtProtectionInstance) => (
        <Space>
          <InputNumber
            min={0.1}
            max={protection?.quota_gb}
            step={1}
            precision={2}
            style={{ width: 110 }}
            value={thresholdDrafts[r.instance_id] ?? r.threshold_gb}
            onChange={(v) => setThresholdDrafts((d) => ({ ...d, [r.instance_id]: Number(v) }))}
          />
          <Button size="small" type="primary" loading={savingId === r.instance_id} onClick={() => onSaveThreshold(r)}>
            保存
          </Button>
          {!r.threshold_is_default && (
            <Button size="small" loading={savingId === r.instance_id} onClick={() => saveThreshold(r.instance_id, { reset_threshold: true })}>
              恢复默认
            </Button>
          )}
          {r.threshold_is_default && <Tag>默认 90%</Tag>}
        </Space>
      ),
    },
    {
      title: '保护状态', key: 'protection', width: 220,
      render: (_: unknown, r: AliCdtProtectionInstance) => (
        <div>
          {r.over_limit ? (
            <Tag color="red">超限已停机</Tag>
          ) : !r.enabled ? (
            <Tag>未启用</Tag>
          ) : (
            <Tag color="green">保护中</Tag>
          )}
          {r.over_limit_at && <div style={{ fontSize: 12, color: 'rgba(0,0,0,0.45)' }}>{fmtTime(r.over_limit_at)}</div>}
          {r.last_error && <div style={{ fontSize: 12, color: '#cf1322' }}>{r.last_error}</div>}
        </div>
      ),
    },
    {
      title: '启用', key: 'enabled', width: 80,
      render: (_: unknown, r: AliCdtProtectionInstance) => (
        <Switch
          checked={r.enabled}
          loading={savingId === r.instance_id}
          onChange={(v) => saveThreshold(r.instance_id, { enabled: v })}
        />
      ),
    },
  ];

  const instances = data?.instances ?? [];
  const selected = useMemo(
    () => instances.filter((i) => selectedIds.includes(i.instance_id)),
    [instances, selectedIds],
  );

  const metricOf = (inst: { metrics: { metric: string; points: { time: string; value: number }[] }[] }, code: string) =>
    inst.metrics.find((m) => m.metric === code);

  // 公网入/出聚合
  const bwIn = useMemo(
    () => aggregate(selected.map((i) => metricOf(i, 'internet_in') ?? { points: [] })),
    [selected],
  );
  const bwOut = useMemo(
    () => aggregate(selected.map((i) => metricOf(i, 'internet_out') ?? { points: [] })),
    [selected],
  );
  const times = useMemo(() => {
    const set = new Set([...bwIn.times, ...bwOut.times]);
    return [...set].sort();
  }, [bwIn, bwOut]);
  const inByTime = useMemo(() => new Map(bwIn.times.map((t, k) => [t, bwIn.values[k]])), [bwIn]);
  const outByTime = useMemo(() => new Map(bwOut.times.map((t, k) => [t, bwOut.values[k]])), [bwOut]);

  const bwOption = useMemo<EChartsOption>(
    () => ({
      tooltip: { trigger: 'axis', valueFormatter: (v) => `${Number(v).toFixed(2)} Mbps` },
      legend: { data: ['公网入带宽', '公网出带宽'] },
      grid: { left: 48, right: 16, top: 40, bottom: 24 },
      xAxis: { type: 'category', boundaryGap: false, data: times.map(fmtTime) },
      yAxis: { type: 'value', name: 'Mbps' },
      dataZoom: [{ type: 'inside' }, { type: 'slider', height: 20 }],
      series: [
        {
          name: '公网入带宽', type: 'line', smooth: true, showSymbol: false,
          data: times.map((t) => Number(((inByTime.get(t) ?? 0) * BPS_TO_MBPS).toFixed(2))),
          lineStyle: { width: 2.5, color: '#2f6df6' },
          areaStyle: { opacity: 0.2, color: '#2f6df6' },
        },
        {
          name: '公网出带宽', type: 'line', smooth: true, showSymbol: false,
          data: times.map((t) => Number(((outByTime.get(t) ?? 0) * BPS_TO_MBPS).toFixed(2))),
          lineStyle: { width: 2.5, color: '#12b76a' },
          areaStyle: { opacity: 0.15, color: '#12b76a' },
        },
      ],
    }),
    [times, inByTime, outByTime],
  );

  // CPU：每实例一条曲线
  const cpuOption = useMemo<EChartsOption>(() => {
    const allTimes = new Set<string>();
    const perInst = selected.map((i) => {
      const m = metricOf(i, 'cpu_total');
      const mp = new Map((m?.points ?? []).map((p) => [p.time, p.value]));
      mp.forEach((_, t) => allTimes.add(t));
      return { name: i.instance_name || i.instance_id, mp };
    });
    const ts = [...allTimes].sort();
    return {
      tooltip: { trigger: 'axis', valueFormatter: (v) => `${Number(v).toFixed(1)} %` },
      legend: { type: 'scroll', data: perInst.map((p) => p.name) },
      grid: { left: 48, right: 16, top: 40, bottom: 24 },
      xAxis: { type: 'category', boundaryGap: false, data: ts.map(fmtTime) },
      yAxis: { type: 'value', name: '%', min: 0, max: 100 },
      dataZoom: [{ type: 'inside' }, { type: 'slider', height: 20 }],
      series: perInst.map((p) => ({
        name: p.name, type: 'line', smooth: true, showSymbol: false,
        data: ts.map((t) => (p.mp.get(t) ?? 0)),
        lineStyle: { width: 2 },
      })),
    };
  }, [selected]);

  const summary = data?.summary;
  const hasData = instances.length > 0;

  return (
    <div>
      <Card style={{ marginBottom: 16 }}>
        <Space wrap>
          <Select
            placeholder="选择阿里云租户"
            style={{ width: 220 }}
            value={tenantId}
            onChange={(v) => { setTenantId(v); setRegionId(tenants.find((t) => t.id === v)?.region); }}
            options={tenants.map((t) => ({ label: `${t.name}（${t.region}）`, value: t.id }))}
          />
          <Select
            placeholder="地域（默认租户地域）"
            allowClear
            style={{ width: 220 }}
            value={regionId}
            onChange={setRegionId}
            options={regions}
            showSearch
            optionFilterProp="label"
          />
          <Select style={{ width: 140 }} value={hours} onChange={setHours} options={HOURS_OPTIONS} />
          <Select
            placeholder="实例（默认全部）"
            mode="multiple"
            allowClear
            maxTagCount="responsive"
            style={{ width: 300 }}
            value={selectedIds}
            onChange={setSelectedIds}
            options={instances.map((i) => ({ label: i.instance_name || i.instance_id, value: i.instance_id }))}
          />
          <Button icon={<ReloadOutlined />} onClick={() => { fetchData(); fetchCdt(); fetchProtection(); }} loading={loading}>
            刷新
          </Button>
        </Space>
      </Card>

      {tenants.length === 0 ? (
        <Card>
          <Empty description="还没有阿里云租户，请先到「租户管理」页添加" />
        </Card>
      ) : (
        <Spin spinning={loading}>
          <Card title="CDT 流量（当月累计 · 定时采样）" style={{ marginBottom: 16 }} extra={<Button size="small" icon={<ReloadOutlined />} onClick={fetchCdt} loading={cdtLoading}>刷新</Button>}>
            {cdtLoading && !cdt ? (
              <Spin />
            ) : cdtError ? (
              <Alert type="error" showIcon message={cdtError} />
            ) : !cdt || !cdt.available ? (
              <Alert
                type={cdt?.error_kind === 'permission' ? 'warning' : 'info'}
                showIcon
                message={
                  cdt?.error_kind === 'permission'
                    ? 'CDT 流量读不到：账号缺少 AliyunCDTReadOnlyAccess 权限，请给该 AK 授权后等待下次采样'
                    : '暂无 CDT 流量数据'
                }
                description={cdt?.error ?? '定时采样每 5 分钟执行一次，请稍后刷新'}
              />
            ) : (
              <>
                <Row gutter={16} align="middle">
                  <Col xs={24} sm={8}>
                    <Statistic title={`已用流量（${cdt.pool_label}流量包）`} value={cdt.used_gb ?? 0} suffix="GB" precision={2} />
                  </Col>
                  <Col xs={24} sm={8}>
                    <Statistic title="月度配额" value={cdt.quota_gb} suffix="GB" precision={0} />
                  </Col>
                  <Col xs={24} sm={8}>
                    <div style={{ color: 'rgba(0,0,0,0.45)', fontSize: 14, marginBottom: 4 }}>采样时间</div>
                    <div>{cdt.sampled_at ? fmtTime(cdt.sampled_at) : '-'}</div>
                  </Col>
                </Row>
                <Progress
                  percent={Math.min(cdt.used_pct ?? 0, 100)}
                  status={(cdt.used_pct ?? 0) >= 100 ? 'exception' : 'active'}
                  format={(p) => `${p?.toFixed(1)}%`}
                  style={{ marginTop: 12 }}
                />
              </>
            )}
          </Card>

          <Card
            title="CDT 流量保护（超限自动停机）"
            style={{ marginBottom: 16 }}
            extra={<Button size="small" icon={<ReloadOutlined />} onClick={fetchProtection} loading={protectionLoading}>刷新</Button>}
          >
            {protectionLoading && !protection ? (
              <Spin />
            ) : protectionError ? (
              <Alert type="error" showIcon message={protectionError} />
            ) : !protection ? (
              <Alert type="info" showIcon message="暂无保护状态数据" />
            ) : (
              <>
                <div style={{ marginBottom: 12 }}>
                  当月判定用流量：<b>{protection.used_gb.toFixed(2)} GB</b>
                  （{protection.pool_label}流量包，配额 {protection.quota_gb} GB）
                  {protection.used_source === 'reused' && <Tag color="orange" style={{ marginLeft: 8 }}>沿用本月旧值</Tag>}
                  {protection.used_source === 'new_month_zero' && <Tag color="blue" style={{ marginLeft: 8 }}>新计费月</Tag>}
                  {protection.used_note && <span style={{ color: 'rgba(0,0,0,0.45)', marginLeft: 8 }}>{protection.used_note}</span>}
                </div>
                <Table<AliCdtProtectionInstance>
                  size="small"
                  rowKey="instance_id"
                  dataSource={protection.instances}
                  columns={protectionColumns}
                  pagination={false}
                  locale={{ emptyText: '该租户下暂无实例（保护覆盖全部实例，有实例后自动出现）' }}
                />
                <div style={{ marginTop: 8, fontSize: 12, color: 'rgba(0,0,0,0.45)' }}>
                  阈值默认配额的 90%，超限时自动按节省停机停机（不支持则退化普通停机），流量回落后标记自动清除（不会自动开机）。
                  超限实例手动开机将被拒绝，请调高阈值或等下月流量重置。
                </div>
              </>
            )}
          </Card>

          <Row gutter={16} style={{ marginBottom: 16 }}>
            <Col xs={24} sm={6}>
              <Card>
                <Statistic
                  title="当前总公网入带宽"
                  value={((summary?.total_in_bps ?? 0) * BPS_TO_MBPS).toFixed(2)}
                  suffix="Mbps"
                  precision={2}
                  prefix={<ArrowDownOutlined />}
                />
              </Card>
            </Col>
            <Col xs={24} sm={6}>
              <Card>
                <Statistic
                  title="当前总公网出带宽"
                  value={((summary?.total_out_bps ?? 0) * BPS_TO_MBPS).toFixed(2)}
                  suffix="Mbps"
                  precision={2}
                  prefix={<ArrowUpOutlined />}
                />
              </Card>
            </Col>
            <Col xs={24} sm={6}>
              <Card>
                <Statistic title="实例数" value={instances.length} suffix="台" />
              </Card>
            </Col>
            <Col xs={24} sm={6}>
              <Card>
                <Statistic
                  title="数据时间"
                  value={summary?.time ? fmtTime(summary.time) : '-'}
                />
              </Card>
            </Col>
          </Row>

          {!hasData && !loading ? (
            <Card>
              <Empty description="该地域暂无实例（或实例无监控数据）" />
            </Card>
          ) : (
            <>
              <Card title="公网带宽聚合（选中实例求和，CMS 1 分钟粒度）" style={{ marginBottom: 16 }}>
                {times.length === 0 ? (
                  <Empty description="暂无带宽数据" />
                ) : (
                  <Chart option={bwOption} height={380} />
                )}
              </Card>
              <Card title="CPU 使用率（按实例）">
                {selected.length === 0 ? (
                  <Empty description="请先选择实例" />
                ) : (
                  <Chart option={cpuOption} height={340} />
                )}
              </Card>
            </>
          )}
        </Spin>
      )}
    </div>
  );
}
