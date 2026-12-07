import { api } from './client';

/** 云盘（归一化卷） */
export interface AliDisk {
  id: string;
  name: string;
  region: string;
  zone: string;
  size_gb: number;
  status: string;
  volume_type: string;
  attached_instance_id: string | null;
  created_at: string | null;
}

export interface AliSnapshot {
  id: string;
  name: string;
  disk_id: string;
  disk_name: string;
  size_gb: number;
  status: string;
  progress: string;
  created_at: string;
  usage: string;
}

export interface AliEip {
  id: string;
  ip: string;
  status: string;
  instance_id: string;
  instance_type: string;
  bandwidth: string;
  internet_charge_type: string;
  created_at: string;
}

export interface MetricChart {
  metric: string;
  title: string;
  points: { time: string; value: number }[];
  error?: string;
}

export async function listAliDisks(tenantId: number): Promise<AliDisk[]> {
  const resp = await api.get('/api/v1/aliyun/disks', { params: { tenant_id: tenantId } });
  return (resp.data as AliDisk[]) ?? [];
}

export async function resizeAliDisk(tenantId: number, diskId: string, newSizeGb: number): Promise<void> {
  await api.post(`/api/v1/aliyun/disks/${encodeURIComponent(diskId)}/resize`, {
    tenant_id: tenantId, new_size_gb: newSizeGb,
  });
}

export async function listAliSnapshots(tenantId: number, diskId?: string): Promise<AliSnapshot[]> {
  const resp = await api.get('/api/v1/aliyun/snapshots', {
    params: { tenant_id: tenantId, ...(diskId ? { disk_id: diskId } : {}) },
  });
  return (resp.data as AliSnapshot[]) ?? [];
}

export async function createAliSnapshot(tenantId: number, diskId: string, name: string): Promise<void> {
  await api.post('/api/v1/aliyun/snapshots', { tenant_id: tenantId, disk_id: diskId, name });
}

export async function deleteAliSnapshot(tenantId: number, snapshotId: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/snapshots/${encodeURIComponent(snapshotId)}`, {
    params: { tenant_id: tenantId },
  });
}

export async function listAliEips(tenantId: number): Promise<AliEip[]> {
  const resp = await api.get('/api/v1/aliyun/eips', { params: { tenant_id: tenantId } });
  return (resp.data as AliEip[]) ?? [];
}

export async function allocateAliEip(tenantId: number, bandwidth: number): Promise<{ allocation_id: string; ip: string }> {
  const resp = await api.post('/api/v1/aliyun/eips', { tenant_id: tenantId, bandwidth });
  return resp.data as { allocation_id: string; ip: string };
}

export async function bindAliEip(tenantId: number, allocationId: string, instanceId: string): Promise<void> {
  await api.post('/api/v1/aliyun/eips/bind', {
    tenant_id: tenantId, allocation_id: allocationId, instance_id: instanceId,
  });
}

export async function unbindAliEip(tenantId: number, allocationId: string, instanceId: string): Promise<void> {
  await api.post('/api/v1/aliyun/eips/unbind', {
    tenant_id: tenantId, allocation_id: allocationId, instance_id: instanceId,
  });
}

export async function releaseAliEip(tenantId: number, allocationId: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/eips/${encodeURIComponent(allocationId)}`, {
    params: { tenant_id: tenantId },
  });
}

export async function getAliInstanceMetrics(tenantId: number, instanceId: string, hours = 6, regionId?: string): Promise<MetricChart[]> {
  const resp = await api.get(`/api/v1/aliyun/instances/${encodeURIComponent(instanceId)}/metrics`, {
    params: { tenant_id: tenantId, hours, region_id: regionId || undefined },
  });
  const data = resp.data as { charts?: MetricChart[] };
  return data.charts ?? [];
}

/** 镜像 */
export interface AliImage {
  id: string;
  name: string;
  os_name: string;
  os_type: string;
  architecture: string;
  size_gb: number;
  status: string;
  created_at: string;
  description: string;
}

export async function listAliImages(tenantId: number, regionId?: string): Promise<AliImage[]> {
  const resp = await api.get('/api/v1/aliyun/images', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return (resp.data as AliImage[]) ?? [];
}

export async function listAliPublicImages(tenantId: number, osType = 'linux', regionId?: string): Promise<AliImage[]> {
  const resp = await api.get('/api/v1/aliyun/images/public', { params: { tenant_id: tenantId, os_type: osType, region_id: regionId || undefined } });
  return (resp.data as AliImage[]) ?? [];
}

export async function createAliImage(tenantId: number, body: {
  instance_id?: string; snapshot_id?: string; name: string; description?: string; region_id?: string;
}): Promise<void> {
  await api.post('/api/v1/aliyun/images', { tenant_id: tenantId, ...body });
}

export async function deleteAliImage(tenantId: number, imageId: string, regionId?: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/images/${encodeURIComponent(imageId)}`, { params: { tenant_id: tenantId, region_id: regionId || undefined } });
}

/** 导入镜像（ImportImage）：镜像文件须先在同地域 OSS；首次导入需在 RAM 控制台
 *  给 ECS 授权 AliyunECSImageImportDefaultRole。 */
export async function importAliImage(tenantId: number, body: {
  region_id?: string; image_name: string; oss_bucket: string; oss_object: string;
  format: string; platform: string; architecture: string; os_type: string;
  disk_image_size?: number; role_name?: string;
}): Promise<{ image_id: string; task_id: string; region_id: string }> {
  const resp = await api.post('/api/v1/aliyun/images/import', { tenant_id: tenantId, ...body });
  return resp.data as { image_id: string; task_id: string; region_id: string };
}

/** 费用 */
export interface AliBilling {
  balance: { available_amount: string; credit_amount: string; currency: string };
  bill: { billing_cycle: string; total: number; products: { product: string; product_code: string; amount: number; currency: string }[]; error?: string };
}

export async function getAliBilling(tenantId: number): Promise<AliBilling> {
  const resp = await api.get('/api/v1/aliyun/billing/summary', { params: { tenant_id: tenantId } });
  return resp.data as AliBilling;
}

/** 租户总览（余额 + 当月账单 + 默认地域资源数，只读；各小节失败时为 null） */
export interface AliyunOverview {
  region: string;
  balance: { available_amount: string; credit_amount: string; currency: string } | null;
  bill: { billing_cycle: string; total: number; products: { product: string; product_code: string; amount: number; currency: string }[]; error?: string } | null;
  resources: { instances: number | null; rds: number | null; vpcs: number | null; buckets: number | null };
}
export async function getAliyunOverview(tenantId: number): Promise<AliyunOverview> {
  const resp = await api.get('/api/v1/aliyun/overview', { params: { tenant_id: tenantId } });
  return resp.data as AliyunOverview;
}

/** 实例规格 / 交换机 */
export interface AliInstanceType { id: string; cpu: number; memory_gb: number; family: string }
export interface AliVSwitch { id: string; name: string; zone_id: string; cidr: string; vpc_id: string }

export async function listAliInstanceTypes(tenantId: number, zoneId = '', regionId?: string): Promise<AliInstanceType[]> {
  const resp = await api.get('/api/v1/aliyun/instance-types', { params: { tenant_id: tenantId, zone_id: zoneId, region_id: regionId || undefined } });
  return (resp.data as AliInstanceType[]) ?? [];
}

export async function listAliVSwitches(tenantId: number, zoneId = '', regionId?: string): Promise<AliVSwitch[]> {
  const resp = await api.get('/api/v1/aliyun/vswitches', { params: { tenant_id: tenantId, zone_id: zoneId, region_id: regionId || undefined } });
  return (resp.data as AliVSwitch[]) ?? [];
}

/** 抢占式任务 */
export interface AliSpotTask {
  id: number; tenant_id: number; name: string;
  region_id: string; zone_id: string; instance_type: string; image_id: string;
  vswitch_id: string; security_group_id: string;
  spot_strategy: string; spot_price_limit: string | null;
  system_disk_category: string; system_disk_size: number;
  bandwidth_out: number; instance_name: string;
  status: string; interval_sec: number; max_attempts: number;
  attempts: number; last_error: string | null;
  recent_logs: { time: string; ok: boolean; error: string; instance_id: string }[];
  last_attempt_at: string | null; next_attempt_at: string | null;
  created_instance_id: string | null;
}

export interface AliSpotTaskInput {
  tenant_id: number; name: string; region_id: string; zone_id?: string;
  instance_type: string; image_id: string; vswitch_id: string; security_group_id: string;
  spot_strategy?: string; spot_price_limit?: string;
  system_disk_category?: string; system_disk_size?: number;
  bandwidth_out?: number; instance_name?: string;
  interval_sec?: number; max_attempts?: number;
}

export async function listAliSpotTasks(tenantId: number, regionId?: string): Promise<AliSpotTask[]> {
  const resp = await api.get('/api/v1/aliyun/spot-tasks', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return (resp.data as AliSpotTask[]) ?? [];
}

export async function createAliSpotTask(body: AliSpotTaskInput): Promise<AliSpotTask> {
  const resp = await api.post('/api/v1/aliyun/spot-tasks', body);
  return resp.data as AliSpotTask;
}

export async function startAliSpotTask(id: number): Promise<void> {
  await api.post(`/api/v1/aliyun/spot-tasks/${id}/start`);
}

export async function pauseAliSpotTask(id: number): Promise<void> {
  await api.post(`/api/v1/aliyun/spot-tasks/${id}/pause`);
}

export async function deleteAliSpotTask(id: number): Promise<void> {
  await api.delete(`/api/v1/aliyun/spot-tasks/${id}`);
}

export interface RamUser {
  user_name: string;
  display_name: string;
  mobile: string;
  email: string;
  comments: string;
  create_date: string;
}

export interface RamAccessKey {
  access_key_id: string;
  status: string;
  create_date: string;
}

/** RAM 用户列表 */
export async function listRamUsers(tenantId: number): Promise<RamUser[]> {
  const resp = await api.get('/api/v1/aliyun/ram/users', { params: { tenant_id: tenantId } });
  return resp.data as RamUser[];
}

/** 创建 RAM 用户 */
export async function createRamUser(tenantId: number, body: {
  user_name: string; display_name?: string; mobile_phone?: string; email?: string; comments?: string;
}): Promise<{ user_name: string }> {
  const resp = await api.post('/api/v1/aliyun/ram/users', { tenant_id: tenantId, ...body });
  return resp.data as { user_name: string };
}

/** 删除 RAM 用户（含其 AccessKey） */
export async function deleteRamUser(tenantId: number, userName: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/ram/users/${encodeURIComponent(userName)}`, { params: { tenant_id: tenantId } });
}

/** RAM 用户 AccessKey 列表 */
export async function listRamAccessKeys(tenantId: number, userName: string): Promise<RamAccessKey[]> {
  const resp = await api.get(`/api/v1/aliyun/ram/users/${encodeURIComponent(userName)}/keys`, { params: { tenant_id: tenantId } });
  return resp.data as RamAccessKey[];
}

/** 创建 AccessKey（Secret 仅返回一次） */
export async function createRamAccessKey(tenantId: number, userName: string): Promise<{ access_key_id: string; access_key_secret: string }> {
  const resp = await api.post(`/api/v1/aliyun/ram/users/${encodeURIComponent(userName)}/keys`, { tenant_id: tenantId });
  return resp.data as { access_key_id: string; access_key_secret: string };
}

/** 删除 AccessKey */
export async function deleteRamAccessKey(tenantId: number, userName: string, keyId: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/ram/users/${encodeURIComponent(userName)}/keys/${encodeURIComponent(keyId)}`, { params: { tenant_id: tenantId } });
}

export interface AliSecurityGroup {
  id: string;
  name: string;
  description: string;
  region: string;
}

export interface AliSgRule {
  direction: string; // ingress / egress
  protocol: string;
  port_range: string;
  cidr: string;
  policy: string;
  priority: string | number;
  description: string;
}

/** 安全组列表 */
export async function listAliSecurityGroups(tenantId: number, regionId?: string): Promise<AliSecurityGroup[]> {
  const resp = await api.get('/api/v1/aliyun/security-groups', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return resp.data as AliSecurityGroup[];
}

/** 安全组规则列表 */
export async function listAliSgRules(tenantId: number, sgId: string, regionId?: string): Promise<AliSgRule[]> {
  const resp = await api.get(`/api/v1/aliyun/security-groups/${encodeURIComponent(sgId)}/rules`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined },
  });
  return resp.data as AliSgRule[];
}

/** 添加安全组规则 */
export async function addAliSgRule(
  tenantId: number,
  sgId: string,
  body: { direction: string; protocol: string; port_range: string; cidr: string; description?: string },
  regionId?: string,
): Promise<void> {
  await api.post(`/api/v1/aliyun/security-groups/${encodeURIComponent(sgId)}/rules`, {
    tenant_id: tenantId,
    region_id: regionId || undefined,
    ...body,
  });
}

/** 删除安全组规则 */
export async function deleteAliSgRule(
  tenantId: number,
  sgId: string,
  rule: { direction: string; protocol: string; port_range: string; cidr: string },
  regionId?: string,
): Promise<void> {
  await api.delete(`/api/v1/aliyun/security-groups/${encodeURIComponent(sgId)}/rules`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined, ...rule },
  });
}

/** 创建安全组 */
export async function createAliSecurityGroup(
  tenantId: number,
  body: { name: string; description?: string; vpc_id?: string },
  regionId?: string,
): Promise<{ security_group_id: string }> {
  const resp = await api.post('/api/v1/aliyun/security-groups', {
    tenant_id: tenantId,
    region_id: regionId || undefined,
    ...body,
  });
  return resp.data as { security_group_id: string };
}

/** 删除安全组 */
export async function deleteAliSecurityGroup(tenantId: number, sgId: string, regionId?: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/security-groups/${encodeURIComponent(sgId)}`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined },
  });
}

/* ---------------- VPC / 交换机 ---------------- */
export interface AliVpc {
  id: string;
  name: string;
  cidr: string;
  description: string;
  status: string;
}

export interface AliVSwitch {
  id: string;
  name: string;
  cidr: string;
  zone_id: string;
  vpc_id: string;
  status: string;
}

export async function listAliVpcs(tenantId: number, regionId?: string): Promise<AliVpc[]> {
  const resp = await api.get('/api/v1/aliyun/vpcs', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return resp.data as AliVpc[];
}

export async function createAliVpc(tenantId: number, body: { name: string; cidr: string; description?: string }, regionId?: string): Promise<{ vpc_id: string }> {
  const resp = await api.post('/api/v1/aliyun/vpcs', { tenant_id: tenantId, region_id: regionId || undefined, ...body });
  return resp.data as { vpc_id: string };
}

export async function deleteAliVpc(tenantId: number, vpcId: string, regionId?: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/vpcs/${encodeURIComponent(vpcId)}`, { params: { tenant_id: tenantId, region_id: regionId || undefined } });
}

export async function listAliVSwitchesFull(tenantId: number, vpcId?: string, regionId?: string): Promise<AliVSwitch[]> {
  const resp = await api.get('/api/v1/aliyun/vswitches', {
    params: { tenant_id: tenantId, vpc_id: vpcId || undefined, region_id: regionId || undefined },
  });
  return resp.data as AliVSwitch[];
}

export async function createAliVSwitch(
  tenantId: number,
  body: { vpc_id: string; zone_id: string; cidr: string; name?: string; description?: string },
  regionId?: string,
): Promise<{ vswitch_id: string }> {
  const resp = await api.post('/api/v1/aliyun/vswitches', { tenant_id: tenantId, region_id: regionId || undefined, ...body });
  return resp.data as { vswitch_id: string };
}

export async function deleteAliVSwitch(tenantId: number, vswitchId: string, regionId?: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/vswitches/${encodeURIComponent(vswitchId)}`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined },
  });
}

/* ---------------- OSS 对象存储 ---------------- */
export interface AliOssBucket {
  name: string;
  location: string;
  creation_date: string;
  storage_class: string;
}

export interface AliOssObject {
  key: string;
  size: number;
  last_modified: string;
  etag: string;
  type: string; // file / dir
}

export async function listAliOssBuckets(tenantId: number): Promise<AliOssBucket[]> {
  const resp = await api.get('/api/v1/aliyun/oss/buckets', { params: { tenant_id: tenantId } });
  return resp.data as AliOssBucket[];
}

export async function createAliOssBucket(tenantId: number, bucketName: string, regionId?: string): Promise<void> {
  await api.post('/api/v1/aliyun/oss/buckets', { tenant_id: tenantId, bucket_name: bucketName, region_id: regionId || undefined });
}

export async function deleteAliOssBucket(tenantId: number, bucketName: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/oss/buckets/${encodeURIComponent(bucketName)}`, { params: { tenant_id: tenantId } });
}

export async function listAliOssObjects(tenantId: number, bucketName: string, prefix = ''): Promise<AliOssObject[]> {
  const resp = await api.get(`/api/v1/aliyun/oss/buckets/${encodeURIComponent(bucketName)}/objects`, {
    params: { tenant_id: tenantId, prefix },
  });
  return resp.data as AliOssObject[];
}

export async function deleteAliOssObject(tenantId: number, bucketName: string, key: string): Promise<void> {
  await api.delete(`/api/v1/aliyun/oss/buckets/${encodeURIComponent(bucketName)}/objects`, {
    params: { tenant_id: tenantId, key },
  });
}

export async function getAliOssDownloadUrl(tenantId: number, bucketName: string, key: string): Promise<string> {
  const resp = await api.get(`/api/v1/aliyun/oss/buckets/${encodeURIComponent(bucketName)}/download-url`, {
    params: { tenant_id: tenantId, key },
  });
  return (resp.data as { url: string }).url;
}

/** 上传进度回调：已传字节 / 总字节 / 平均速度（字节/秒） */
export type OssUploadProgress = (loaded: number, total: number, speedBps: number) => void;

/** 分片大小与后端一致（16 MiB/片）；不超过一片走直传，超过走分片 */
export const OSS_PART_SIZE = 16 * 1024 * 1024;

export async function uploadAliOssObject(
  tenantId: number, bucketName: string, file: File, prefix = '',
  regionId?: string, onProgress?: OssUploadProgress,
): Promise<void> {
  const form = new FormData();
  form.append('file', file);
  const started = Date.now();
  await api.post(`/api/v1/aliyun/oss/buckets/${encodeURIComponent(bucketName)}/upload`, form, {
    params: { tenant_id: tenantId, prefix, region_id: regionId || undefined },
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 0, // 上传不走默认 30 秒超时
    onUploadProgress: (e) => {
      const loaded = Math.min(e.loaded, file.size);
      const secs = Math.max((Date.now() - started) / 1000, 0.001);
      onProgress?.(loaded, file.size, loaded / secs);
    },
  });
  onProgress?.(file.size, file.size, file.size / Math.max((Date.now() - started) / 1000, 0.001));
}

/** 大文件分片上传：initiate → 逐片 upload/part（单片失败重试 2 次）→ complete；
 *  任一步最终失败调 abort 清理已传分片，不留残留。 */
export async function uploadAliOssObjectMultipart(
  tenantId: number, bucketName: string, file: File, prefix = '',
  regionId?: string, onProgress?: OssUploadProgress,
): Promise<void> {
  const base = `/api/v1/aliyun/oss/buckets/${encodeURIComponent(bucketName)}/upload`;
  const initResp = await api.post(`${base}/initiate`, {
    tenant_id: tenantId, filename: file.name, prefix,
    total_size: file.size, region_id: regionId || undefined,
  }, { timeout: 0 });
  const { upload_session_id: sessionId, part_size: partSize, part_count: partCount } =
    initResp.data as { upload_session_id: string; part_size: number; part_count: number };
  const started = Date.now();
  const report = (loaded: number) => {
    const secs = Math.max((Date.now() - started) / 1000, 0.001);
    onProgress?.(Math.min(loaded, file.size), file.size, Math.min(loaded, file.size) / secs);
  };
  try {
    let doneBytes = 0;
    for (let n = 1; n <= partCount; n++) {
      const chunk = file.slice((n - 1) * partSize, Math.min(n * partSize, file.size));
      let lastErr: unknown;
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          const form = new FormData();
          form.append('file', chunk);
          await api.post(`${base}/part`, form, {
            params: { tenant_id: tenantId, upload_session_id: sessionId, part_number: n },
            headers: { 'Content-Type': 'multipart/form-data' },
            timeout: 0,
            // 重试期间不刷错误提示，最终失败由页面统一提示
            ...({ suppressErrorMessage: true } as Record<string, unknown>),
            onUploadProgress: (e) => report(doneBytes + Math.min(e.loaded, chunk.size)),
          });
          lastErr = undefined;
          break;
        } catch (err) {
          lastErr = err;
        }
      }
      if (lastErr) throw lastErr;
      doneBytes += chunk.size;
      report(doneBytes);
    }
    await api.post(`${base}/complete`,
      { tenant_id: tenantId, upload_session_id: sessionId }, { timeout: 0 });
    report(file.size);
  } catch (err) {
    // 失败清理：abort 已传分片（best-effort），再把原错误抛给页面
    await api.post(`${base}/abort`,
      { tenant_id: tenantId, upload_session_id: sessionId },
      { timeout: 0, ...({ suppressErrorMessage: true } as Record<string, unknown>) })
      .catch(() => undefined);
    throw err;
  }
}

/* ---------------- RDS 数据库 ---------------- */
export interface AliRdsInstance {
  id: string;
  name: string;
  engine: string;
  engine_version: string;
  status: string;
  instance_class: string;
  memory: number;
  storage: number;
  connection: string;
  port: number;
  region: string;
  creation_time: string;
  pay_type: string;
  [key: string]: unknown;
}

export interface AliRdsDatabase {
  name: string;
  status: string;
  description: string;
}

export interface AliRdsAccount {
  name: string;
  status: string;
  type: string;
}

export async function listAliRdsInstances(tenantId: number, regionId?: string): Promise<AliRdsInstance[]> {
  const resp = await api.get('/api/v1/aliyun/rds/instances', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return resp.data as AliRdsInstance[];
}

export async function getAliRdsInstance(tenantId: number, dbId: string, regionId?: string): Promise<AliRdsInstance> {
  const resp = await api.get(`/api/v1/aliyun/rds/instances/${encodeURIComponent(dbId)}`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined },
  });
  return resp.data as AliRdsInstance;
}

export async function listAliRdsDatabases(tenantId: number, dbId: string, regionId?: string): Promise<AliRdsDatabase[]> {
  const resp = await api.get(`/api/v1/aliyun/rds/instances/${encodeURIComponent(dbId)}/databases`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined },
  });
  return resp.data as AliRdsDatabase[];
}

export async function listAliRdsAccounts(tenantId: number, dbId: string, regionId?: string): Promise<AliRdsAccount[]> {
  const resp = await api.get(`/api/v1/aliyun/rds/instances/${encodeURIComponent(dbId)}/accounts`, {
    params: { tenant_id: tenantId, region_id: regionId || undefined },
  });
  return resp.data as AliRdsAccount[];
}

/* ---------------- 流量监控 ---------------- */
export interface AliInstanceMetrics {
  instance_id: string;
  instance_name: string;
  metrics: { metric: string; title: string; points: { time: string; value: number }[] }[];
}

export interface AliMonitoringOverview {
  instances: AliInstanceMetrics[];
  summary: { total_in_bps: number; total_out_bps: number; time: string };
}

export async function getAliMonitoringOverview(tenantId: number, regionId?: string, hours = 6): Promise<AliMonitoringOverview> {
  const resp = await api.get('/api/v1/aliyun/monitoring/overview', {
    params: { tenant_id: tenantId, region_id: regionId || undefined, hours },
  });
  return resp.data as AliMonitoringOverview;
}

/* ---------------- CDT 流量 ---------------- */
export interface AliCdtTraffic {
  tenant_id: number;
  pool: string;
  pool_label: string;
  /** 读数不可用时为 null（绝不用 0 冒充） */
  used_gb: number | null;
  quota_gb: number;
  used_pct: number | null;
  available: boolean;
  error: string | null;
  /** permission / api / config / no_data */
  error_kind: string | null;
  sampled_at: string | null;
}

export async function getAliCdtTraffic(tenantId: number, regionId?: string): Promise<AliCdtTraffic> {
  const resp = await api.get('/api/v1/aliyun/cdt-traffic', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return resp.data as AliCdtTraffic;
}

/* ---------------- CDT 流量保护 ---------------- */
export interface AliCdtProtectionInstance {
  instance_id: string;
  instance_name: string;
  status: string;
  threshold_gb: number;
  threshold_is_default: boolean;
  enabled: boolean;
  over_limit: boolean;
  over_limit_at: string | null;
  last_checked_at: string | null;
  last_used_gb: number | null;
  last_stop_mode: string | null;
  last_error: string | null;
}

export interface AliCdtProtection {
  tenant_id: number;
  pool: string;
  pool_label: string;
  /** 判定用流量（GB，带空读数兜底；与 /cdt-traffic 的展示值可能不同） */
  used_gb: number;
  /** live：最新采样 / reused：沿用本月旧值 / new_month_zero：新计费月按 0 */
  used_source: string;
  used_note: string;
  quota_gb: number;
  sampled_at: string | null;
  instances: AliCdtProtectionInstance[];
}

export async function getAliCdtProtection(tenantId: number, regionId?: string): Promise<AliCdtProtection> {
  const resp = await api.get('/api/v1/aliyun/cdt-protection', { params: { tenant_id: tenantId, region_id: regionId || undefined } });
  return resp.data as AliCdtProtection;
}

export async function setAliCdtThreshold(
  tenantId: number,
  instanceId: string,
  patch: { threshold_gb?: number | null; reset_threshold?: boolean; enabled?: boolean },
  regionId?: string,
): Promise<void> {
  await api.post('/api/v1/aliyun/cdt-protection/threshold', {
    tenant_id: tenantId,
    instance_id: instanceId,
    region_id: regionId || undefined,
    ...patch,
  });
}

/* ---------------- CDT 单机保活 ---------------- */
export interface AliKeepalive {
  id: number;
  tenant_id: number;
  instance_id: string;
  instance_name: string;
  /** 实例所在地域（创建时所选地域，保活按此地域执行） */
  region_id: string | null;
  enabled: boolean;
  start_time: string | null;
  end_time: string | null;
  start_day: number | null;
  end_day: number | null;
  /** 人话窗口摘要，如“每天 08:00–20:00 · 1–16 日”，没配窗口为空串 */
  window_text: string;
  in_window: boolean;
  /** 实时实例状态（RUNNING/STOPPED/STARTING/…），实例已释放时为 null */
  instance_status: string | null;
  window_paused: boolean;
  deferred_over_limit: boolean;
  pending_recovery: boolean;
  start_attempts: number;
  last_status: string | null;
  last_action: string | null;
  last_action_at: string | null;
  last_error: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AliKeepaliveInput {
  tenant_id: number;
  instance_id: string;
  start_time?: string | null;
  end_time?: string | null;
  start_day?: number | null;
  end_day?: number | null;
  enabled?: boolean;
  /** 实例所在地域，不填用租户默认地域；创建后保活按此地域执行 */
  region_id?: string | null;
}

export async function listAliKeepalives(tenantId: number): Promise<AliKeepalive[]> {
  const resp = await api.get('/api/v1/aliyun/keepalives', { params: { tenant_id: tenantId } });
  return (resp.data as AliKeepalive[]) ?? [];
}

export async function createAliKeepalive(body: AliKeepaliveInput): Promise<{ id: number }> {
  const resp = await api.post('/api/v1/aliyun/keepalives', body);
  return resp.data as { id: number };
}

export async function updateAliKeepalive(
  id: number,
  body: AliKeepaliveInput,
): Promise<void> {
  await api.put(`/api/v1/aliyun/keepalives/${id}`, body);
}

export async function deleteAliKeepalive(id: number, tenantId: number): Promise<void> {
  await api.delete(`/api/v1/aliyun/keepalives/${id}`, { params: { tenant_id: tenantId } });
}

/* ---------------- CDT 联合换班 ---------------- */
export interface AliShiftMember {
  id: number;
  group_id: number;
  instance_id: string;
  instance_name: string;
  /** 实例所在地域（加组时所选地域，换班按此地域执行） */
  region_id: string | null;
  /** hours 模式下每班工时（小时）；timetable 模式不用；monthly 模式不用 */
  hours: number;
  /** monthly 模式下每轮天数 */
  days: number;
  /** timetable 模式下上班时刻（HH:MM） */
  start_time: string | null;
  position: number;
  enabled: boolean;
  /** 实时实例状态（RUNNING/STOPPED/STARTING/…），实例已释放时为 null */
  instance_status: string | null;
  public_ip: string | null;
  over_limit: boolean;
}

export interface AliShiftGroup {
  id: number;
  tenant_id: number;
  name: string;
  rotation_mode: 'hours' | 'timetable' | 'monthly';
  rotation_mode_label: string;
  anchor_at: number | null;
  enabled: boolean;
  breaker: boolean;
  breaker_reason: string | null;
  breaker_at: string | null;
  member_count: number;
  current_duty_instance_id: string | null;
  current_duty_instance_name: string | null;
  /** 当前班次开始时间戳（unix 秒），无成员时为 null */
  current_slot: number | null;
  /** 下一班开始时间戳（unix 秒），无成员时为 null */
  next_switch_at: number | null;
  open_run_phase: string | null;
  open_run_slot: number | null;
  members: AliShiftMember[];
}

export interface AliShiftGroupInput {
  tenant_id: number;
  name: string;
  rotation_mode: 'hours' | 'timetable' | 'monthly';
  anchor_at?: number | null;
  enabled?: boolean;
}

export interface AliShiftMemberInput {
  tenant_id: number;
  instance_id: string;
  hours?: number | null;
  days?: number | null;
  start_time?: string | null;
  position?: number | null;
  enabled?: boolean;
  /** 实例所在地域，不填用租户默认地域；加组后换班按此地域执行 */
  region_id?: string | null;
}

export interface AliShiftRun {
  group_id: number;
  /** 班次开始时间戳（unix 秒） */
  slot: number;
  scheduled_instance_id: string;
  duty_instance_id: string;
  phase: string;
  failover: boolean;
  failover_from: string;
  failover_reason: string;
  manual: boolean;
  start_attempts: number;
  started_at: number;
  ended_at: number | null;
  notes: string | null;
}

export async function listAliShiftGroups(tenantId: number): Promise<AliShiftGroup[]> {
  const resp = await api.get('/api/v1/aliyun/shift-groups', { params: { tenant_id: tenantId } });
  return (resp.data as AliShiftGroup[]) ?? [];
}

export async function createAliShiftGroup(body: AliShiftGroupInput): Promise<{ id: number }> {
  const resp = await api.post('/api/v1/aliyun/shift-groups', body);
  return resp.data as { id: number };
}

export async function updateAliShiftGroup(
  id: number,
  body: AliShiftGroupInput,
): Promise<void> {
  await api.put(`/api/v1/aliyun/shift-groups/${id}`, body);
}

export async function deleteAliShiftGroup(id: number, tenantId: number): Promise<void> {
  await api.delete(`/api/v1/aliyun/shift-groups/${id}`, { params: { tenant_id: tenantId } });
}

export async function addAliShiftMember(
  groupId: number,
  body: AliShiftMemberInput,
): Promise<{ id: number }> {
  const resp = await api.post(`/api/v1/aliyun/shift-groups/${groupId}/members`, body);
  return resp.data as { id: number };
}

export async function updateAliShiftMember(
  groupId: number,
  memberId: number,
  body: AliShiftMemberInput,
): Promise<void> {
  await api.put(`/api/v1/aliyun/shift-groups/${groupId}/members/${memberId}`, body);
}

export async function deleteAliShiftMember(
  groupId: number,
  memberId: number,
  tenantId: number,
): Promise<void> {
  await api.delete(`/api/v1/aliyun/shift-groups/${groupId}/members/${memberId}`, {
    params: { tenant_id: tenantId },
  });
}

export async function manualAliShift(
  groupId: number,
  tenantId: number,
  targetInstanceId?: string | null,
): Promise<{ target_instance_id: string; target_instance_name: string; note: string }> {
  const resp = await api.post(`/api/v1/aliyun/shift-groups/${groupId}/manual-shift`, {
    tenant_id: tenantId,
    target_instance_id: targetInstanceId ?? null,
  });
  return resp.data as { target_instance_id: string; target_instance_name: string; note: string };
}

export async function resetAliShiftBreaker(groupId: number, tenantId: number): Promise<void> {
  await api.post(`/api/v1/aliyun/shift-groups/${groupId}/reset-breaker`, null, {
    params: { tenant_id: tenantId },
  });
}

export async function listAliShiftRuns(groupId: number, tenantId: number): Promise<AliShiftRun[]> {
  const resp = await api.get(`/api/v1/aliyun/shift-groups/${groupId}/runs`, {
    params: { tenant_id: tenantId },
  });
  return (resp.data as AliShiftRun[]) ?? [];
}

/* ---------------- CDT 流量均衡 ---------------- */
export interface AliBalanceMember {
  id: number;
  group_id: number;
  /** 成员所属的阿里云账号（流量是账号级，组内一账号一台） */
  tenant_id: number;
  instance_id: string;
  instance_name: string;
  /** 实例所在地域（加组时所选地域，均衡按此地域执行） */
  region_id: string | null;
  position: number;
  enabled: boolean;
  /** 下班后：stop 被换下来后停机 / keep_running 被换下来后保持运行 */
  off_duty_action: 'stop' | 'keep_running';
  /** 实时实例状态（RUNNING/STOPPED/STARTING/…），实例已释放时为 null */
  instance_status: string | null;
  public_ip: string | null;
  /** 当月已用流量（GB），读不到时为 null */
  used_gb: number | null;
  /** 流量来源：live 最新采样 / reused 沿用本月旧读数 / new_month_zero 本月暂无读数 */
  used_source: string;
  used_readable: boolean;
  quota_gb: number;
  threshold_gb: number;
  over_limit: boolean;
  is_running: boolean;
}

export interface AliBalanceGroup {
  id: number;
  tenant_id: number;
  name: string;
  eval_period_hours: number;
  diff_threshold_gb: number;
  /** 最短当班（分钟），固定 30 */
  min_duty_minutes: number;
  enabled: boolean;
  /** idle 正常 / evaluating 评估中 / switching 切换中 / exhausted 耗尽 / disabled 已停用 */
  phase: string;
  exhausted: boolean;
  exhausted_reason: string | null;
  exhausted_at: string | null;
  last_eval_slot: number | null;
  /** 下次评估边界时间戳（unix 秒） */
  next_eval_at: number;
  running_instance_id: string | null;
  running_instance_name: string | null;
  running_since: number | null;
  open_run_phase: string | null;
  open_run_slot: number | null;
  last_run_phase: string | null;
  last_run_notes: string | null;
  member_count: number;
  members: AliBalanceMember[];
}

export interface AliBalanceGroupInput {
  tenant_id: number;
  name: string;
  eval_period_hours: number;
  diff_threshold_gb: number;
  enabled?: boolean;
}

export interface AliBalanceMemberInput {
  tenant_id: number;
  instance_id: string;
  position?: number | null;
  enabled?: boolean;
  /** 实例所在地域，不填用成员租户默认地域；加组后均衡按此地域执行 */
  region_id?: string | null;
  /** 下班后：stop 停机（默认）/ keep_running 保持运行 */
  off_duty_action?: 'stop' | 'keep_running';
}

export interface AliBalanceRun {
  group_id: number;
  /** 评估整点边界时间戳（unix 秒） */
  slot: number;
  running_instance_id: string;
  target_instance_id: string;
  phase: string;
  start_attempts: number;
  started_at: number;
  ended_at: number | null;
  notes: string | null;
}

export async function listAliBalanceGroups(tenantId: number): Promise<AliBalanceGroup[]> {
  const resp = await api.get('/api/v1/aliyun/balance-groups', { params: { tenant_id: tenantId } });
  return (resp.data as AliBalanceGroup[]) ?? [];
}

export async function createAliBalanceGroup(body: AliBalanceGroupInput): Promise<{ id: number }> {
  const resp = await api.post('/api/v1/aliyun/balance-groups', body);
  return resp.data as { id: number };
}

export async function updateAliBalanceGroup(
  id: number,
  body: AliBalanceGroupInput,
): Promise<void> {
  await api.put(`/api/v1/aliyun/balance-groups/${id}`, body);
}

export async function deleteAliBalanceGroup(id: number, tenantId: number): Promise<void> {
  await api.delete(`/api/v1/aliyun/balance-groups/${id}`, { params: { tenant_id: tenantId } });
}

export async function addAliBalanceMember(
  groupId: number,
  body: AliBalanceMemberInput,
): Promise<{ id: number }> {
  const resp = await api.post(`/api/v1/aliyun/balance-groups/${groupId}/members`, body);
  return resp.data as { id: number };
}

export async function updateAliBalanceMember(
  groupId: number,
  memberId: number,
  body: AliBalanceMemberInput,
): Promise<void> {
  await api.put(`/api/v1/aliyun/balance-groups/${groupId}/members/${memberId}`, body);
}

export async function deleteAliBalanceMember(
  groupId: number,
  memberId: number,
  tenantId: number,
): Promise<void> {
  await api.delete(`/api/v1/aliyun/balance-groups/${groupId}/members/${memberId}`, {
    params: { tenant_id: tenantId },
  });
}

export async function evaluateAliBalanceGroup(
  groupId: number,
  tenantId: number,
): Promise<{ action: string }> {
  const resp = await api.post(`/api/v1/aliyun/balance-groups/${groupId}/evaluate`, {
    tenant_id: tenantId,
  });
  return resp.data as { action: string };
}

export interface AliBalanceManualSwitchResult {
  group_id: number;
  /** settled 已结算 / started 已下发开机 / awaiting 等待运行 / start_failed / stop_failed */
  action: string;
  target_member_id: number;
  target_instance_id: string;
  target_instance_name: string;
  note: string;
}

/** 手动切换：跳过差值阈值与最短当班；memberId 不传 = 切到用量最少的可用成员 */
export async function manualAliBalanceSwitch(
  groupId: number,
  tenantId: number,
  memberId?: number | null,
): Promise<AliBalanceManualSwitchResult> {
  const resp = await api.post(`/api/v1/aliyun/balance-groups/${groupId}/manual-switch`, {
    tenant_id: tenantId,
    member_id: memberId ?? null,
  });
  return resp.data as AliBalanceManualSwitchResult;
}

export async function resetAliBalanceExhausted(groupId: number, tenantId: number): Promise<void> {
  await api.post(`/api/v1/aliyun/balance-groups/${groupId}/reset-exhausted`, null, {
    params: { tenant_id: tenantId },
  });
}

export async function listAliBalanceRuns(groupId: number, tenantId: number): Promise<AliBalanceRun[]> {
  const resp = await api.get(`/api/v1/aliyun/balance-groups/${groupId}/runs`, {
    params: { tenant_id: tenantId },
  });
  return (resp.data as AliBalanceRun[]) ?? [];
}

/* ---------------- 新建实例（按量付费） ---------------- */
export interface AliInstanceCreateInput {
  region_id: string;
  zone_id?: string;
  image_id: string;
  instance_type: string;
  vswitch_id: string;
  security_group_id: string;
  instance_name?: string;
  system_disk_category?: string;
  system_disk_size?: number;
  bandwidth_out?: number;
  internet_charge_type?: string;
  password?: string;
}

export async function createAliInstance(tenantId: number, body: AliInstanceCreateInput): Promise<{ instance_ids: string[] }> {
  const resp = await api.post('/api/v1/aliyun/instances', { tenant_id: tenantId, ...body });
  return resp.data as { instance_ids: string[] };
}
