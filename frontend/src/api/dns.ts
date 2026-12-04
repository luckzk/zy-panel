import { api } from './client';

/** 后端 DNS 记录（与 models.DnsRecord 对齐） */
export interface DnsRecordDto {
  id: number;
  zone_name: string;
  name: string;
  type: 'A' | 'AAAA' | 'CNAME' | 'TXT';
  content: string;
  ttl: number;
  proxied: boolean;
  cf_record_id: string | null;
  note?: string;
  /** ---- CDT DDNS 绑定（Batch 4）---- */
  target_kind: '' | 'server' | 'group' | 'balance';
  target_id: string;
  tenant_id: number | null;
  last_ip: string;
  /** '' 从未同步 / synced 已同步 / skipped 已跳过 / failed 同步失败 / disabled 未启用 */
  last_status: '' | 'synced' | 'skipped' | 'failed' | 'disabled';
  last_at: string | null;
  last_error: string | null;
}

export interface DnsRecordCreate {
  zone_name: string;
  name: string;
  type: string;
  content: string;
  ttl: number;
  proxied: boolean;
}

export interface PullResult {
  pulled: number;
  created: number;
  updated: number;
}

export async function listDnsRecords(): Promise<DnsRecordDto[]> {
  const resp = await api.get('/api/v1/dns/records');
  return (resp.data ?? []) as DnsRecordDto[];
}

export async function createDnsRecord(body: DnsRecordCreate): Promise<DnsRecordDto> {
  const resp = await api.post('/api/v1/dns/records', body);
  return resp.data as DnsRecordDto;
}

export async function updateDnsRecord(id: number, body: Partial<DnsRecordCreate>): Promise<DnsRecordDto> {
  const resp = await api.put(`/api/v1/dns/records/${id}`, body);
  return resp.data as DnsRecordDto;
}

export async function deleteDnsRecord(id: number): Promise<void> {
  await api.delete(`/api/v1/dns/records/${id}`);
}

/** 手动同步单条到 Cloudflare */
export async function syncDnsRecord(id: number): Promise<DnsRecordDto> {
  const resp = await api.post(`/api/v1/dns/records/${id}/sync`);
  return resp.data as DnsRecordDto;
}

/** 从 Cloudflare 拉取 zone 记录并落库 */
export async function pullDnsRecords(zone_name: string): Promise<PullResult> {
  const resp = await api.post('/api/v1/dns/records/pull', { zone_name });
  return resp.data as PullResult;
}

/** Token 配置状态（不回显 token） */
export async function getCloudflareStatus(): Promise<{ configured: boolean }> {
  const resp = await api.get('/api/v1/dns/settings/cloudflare');
  return resp.data as { configured: boolean };
}

/** DDNS 可绑定目标：指定租户的保活实例、换班组与均衡组 */
export interface DnsBindTarget {
  target_kind: 'server' | 'group' | 'balance';
  target_id: string;
  /** 保活实例字段 */
  instance_name?: string;
  status?: string;
  public_ip?: string | null;
  keepalive_enabled?: boolean;
  /** 换班组字段 */
  group_name?: string;
  rotation_mode?: string;
  rotation_mode_label?: string;
  member_count?: number;
  duty_instance_id?: string | null;
  duty_instance_name?: string | null;
  duty_status?: string | null;
  duty_public_ip?: string | null;
  /** 均衡组字段 */
  eval_period_hours?: number;
  diff_threshold_gb?: number;
  running_instance_id?: string | null;
  running_instance_name?: string | null;
  running_status?: string | null;
  running_public_ip?: string | null;
}

export async function getDnsBindTargets(tenantId: number): Promise<DnsBindTarget[]> {
  const resp = await api.get('/api/v1/dns/bind-targets', { params: { tenant_id: tenantId } });
  return (resp.data ?? []) as DnsBindTarget[];
}

/** 设置 / 解除绑定：target_kind 为 '' 时解除绑定 */
export async function setDnsBinding(
  id: number,
  body: { target_kind: string; target_id: string; tenant_id: number | null },
): Promise<DnsRecordDto> {
  const resp = await api.post(`/api/v1/dns/records/${id}/binding`, body);
  return resp.data as DnsRecordDto;
}

/** 保存 Token（加密存储） */
export async function saveCloudflareToken(api_token: string): Promise<void> {
  await api.put('/api/v1/dns/settings/cloudflare', { api_token });
}
