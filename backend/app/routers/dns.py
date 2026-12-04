"""DNS 路由：Cloudflare DNS 记录本地 CRUD + 远端同步 + Token 配置。

- 本地 CRUD 落库后尝试远端同步；远端失败不回滚本地，返回 note 说明。
- Token 经 Fernet 加密存 system_settings，不回显。
"""
import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..core.deps import get_current_user, get_db
from ..core.response import err, ok
from ..db import models
from ..services import cloudflare_service
from ..services.cloudflare_service import CloudflareApiError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/dns", tags=["DNS"])


class DnsRecordCreate(BaseModel):
    zone_name: str
    name: str
    type: str = "A"
    content: str = ""
    ttl: int = 1
    proxied: bool = False


class DnsRecordUpdate(BaseModel):
    name: str | None = None
    type: str | None = None
    content: str | None = None
    ttl: int | None = None
    proxied: bool | None = None


class DnsBindingIn(BaseModel):
    target_kind: str = ""  # '' 解除绑定 / 'server' 保活实例（组类型 Batch 5/6 才开放）
    target_id: str = ""
    tenant_id: int | None = None


class SyncIpIn(BaseModel):
    new_ip: str


class CloudflareTokenIn(BaseModel):
    api_token: str


class PullIn(BaseModel):
    zone_name: str


def _to_out(r: models.DnsRecord) -> dict:
    return {
        "id": r.id,
        "zone_name": r.zone_name,
        "name": r.name,
        "type": r.type,
        "content": r.content,
        "ttl": r.ttl,
        "proxied": r.proxied,
        "cf_record_id": r.cf_record_id,
        # ---- CDT DDNS 绑定（Batch 4）----
        "target_kind": r.target_kind or "",
        "target_id": r.target_id or "",
        "tenant_id": r.tenant_id,
        "last_ip": r.last_ip or "",
        # last_status：'' 从未同步 / synced 已同步 / skipped 已跳过 / failed 同步失败 / disabled 未启用
        "last_status": r.last_status or "",
        "last_at": r.last_at.isoformat() if r.last_at else None,
        "last_error": r.last_error,
    }


def _try_sync(db: Session, record: models.DnsRecord) -> str | None:
    """尝试同步到 Cloudflare；返回失败原因（成功返回 None）。"""
    try:
        cloudflare_service.sync_record_to_cloudflare(db, record)
        return None
    except ValueError as exc:  # 未配置 token 等
        log.info("DNS 记录 %s 未同步到 Cloudflare：%s", record.name, exc)
        return str(exc)
    except (CloudflareApiError, Exception) as exc:
        log.warning("DNS 记录 %s 同步到 Cloudflare 失败：%s", record.name, exc)
        return str(exc)


@router.get("/records", summary="DNS 记录列表")
def list_records(db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    records = db.query(models.DnsRecord).order_by(models.DnsRecord.id.desc()).all()
    return ok([_to_out(r) for r in records])


@router.post("/records", summary="新增 DNS 记录（本地落库 + 尝试同步 Cloudflare）")
def create_record(body: DnsRecordCreate, db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    record = models.DnsRecord(**body.model_dump())
    db.add(record)
    db.commit()
    db.refresh(record)
    fail = _try_sync(db, record)
    note = "已同步到 Cloudflare" if fail is None else f"已落库，同步到 Cloudflare 失败：{fail}"
    return ok({**_to_out(record), "note": note})


@router.put("/records/{record_id}", summary="更新 DNS 记录（本地 + 尝试同步 Cloudflare）")
def update_record(
    record_id: int,
    body: DnsRecordUpdate,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    record = db.get(models.DnsRecord, record_id)
    if record is None:
        return err(7001, "记录不存在", status=404)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(record, key, value)
    db.commit()
    fail = _try_sync(db, record)
    note = "已同步到 Cloudflare" if fail is None else f"已更新本地，同步到 Cloudflare 失败：{fail}"
    return ok({**_to_out(record), "note": note})


@router.delete("/records/{record_id}", summary="删除 DNS 记录（本地 + 尝试删除远端）")
def delete_record(record_id: int, db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    record = db.get(models.DnsRecord, record_id)
    if record is None:
        return err(7001, "记录不存在", status=404)
    remote_note = ""
    try:
        if cloudflare_service.has_token(db) and record.cf_record_id:
            cloudflare_service.delete_remote_record(db, record)
            remote_note = "，远端记录已删除"
    except (CloudflareApiError, ValueError, Exception) as exc:
        log.warning("删除远端 DNS 记录 %s 失败：%s", record.name, exc)
        remote_note = f"，删除远端记录失败：{exc}"
    db.delete(record)
    db.commit()
    return ok(msg=f"删除成功{remote_note}")


@router.get("/bind-targets", summary="DDNS 可绑定目标：指定租户的保活实例、换班组与均衡组")
def list_bind_targets(
    tenant_id: int,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    """绑定选择器用：返回该租户下真实存在的保活实例、启用中的换班组与均衡组。"""
    from ..providers import get_provider
    from ..providers.base import ProviderError

    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(3004, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "oci") != "aliyun":
        return err(3002, "绑定目标只支持阿里云租户", status=400)
    rows = (
        db.query(models.Keepalive)
        .filter(models.Keepalive.tenant_id == tenant_id)
        .order_by(models.Keepalive.id.asc())
        .all()
    )
    try:
        provider = get_provider(tenant)
        instances = {inst.id: inst for inst in provider.list_instances()}
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    out = []
    for row in rows:
        inst = instances.get(row.instance_id)
        if inst is None:
            continue  # 实例已释放，不再可绑
        out.append({
            "target_kind": "server",
            "target_id": row.instance_id,
            "instance_name": inst.name,
            "status": inst.status.value,
            "public_ip": inst.public_ip,
            "keepalive_enabled": bool(row.enabled),
        })
    # 换班组（Batch 5）：只返回启用中的组，附当前当班实例（供选择器展示）。
    from ..services import cdt_shift_service
    groups = (
        db.query(models.ShiftGroup)
        .filter(models.ShiftGroup.tenant_id == tenant_id,
                models.ShiftGroup.enabled.is_(True))
        .order_by(models.ShiftGroup.id.asc())
        .all()
    )
    for group in groups:
        members = cdt_shift_service.active_members(db, group.id)
        duty_id, _reason = cdt_shift_service.current_duty_instance(db, group)
        duty_inst = instances.get(duty_id) if duty_id else None
        out.append({
            "target_kind": "group",
            "target_id": str(group.id),
            "group_name": group.name,
            "rotation_mode": group.rotation_mode,
            "rotation_mode_label": cdt_shift_service.ROTATION_MODE_LABELS.get(
                group.rotation_mode, group.rotation_mode),
            "member_count": len(members),
            "duty_instance_id": duty_id,
            "duty_instance_name": duty_inst.name if duty_inst else None,
            "duty_status": duty_inst.status.value if duty_inst else None,
            "duty_public_ip": duty_inst.public_ip if duty_inst else None,
        })
    # 均衡组（Batch 6）：只返回归属该租户且启用中的组，附当前在跑成员（供选择器展示）。
    from ..services import cdt_balance_service
    balance_groups = (
        db.query(models.BalanceGroup)
        .filter(models.BalanceGroup.tenant_id == tenant_id,
                models.BalanceGroup.enabled.is_(True))
        .order_by(models.BalanceGroup.id.asc())
        .all()
    )
    for bgroup in balance_groups:
        bmembers = cdt_balance_service.active_members(db, bgroup.id)
        running_id, running_tenant_id, _reason = cdt_balance_service.current_running_instance(db, bgroup)
        running_inst = None
        running_member = next((m for m in bmembers if m.instance_id == running_id), None)
        if running_id is not None and running_tenant_id == tenant_id:
            running_inst = instances.get(running_id)
        out.append({
            "target_kind": "balance",
            "target_id": str(bgroup.id),
            "group_name": bgroup.name,
            "eval_period_hours": bgroup.eval_period_hours,
            "diff_threshold_gb": bgroup.diff_threshold_gb,
            "member_count": len(bmembers),
            "running_instance_id": running_id,
            "running_instance_name": (running_inst.name if running_inst
                                      else (running_member.instance_name if running_member else None)),
            "running_status": running_inst.status.value if running_inst else None,
            "running_public_ip": running_inst.public_ip if running_inst else None,
        })
    return ok(out)


@router.post("/records/{record_id}/binding", summary="设置 / 解除 DNS 记录的 DDNS 绑定（显式绑定，写审计）")
def set_binding(
    record_id: int,
    body: DnsBindingIn,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    from ..core.audit import write_log
    from ..providers import get_provider
    from ..providers.base import ProviderError
    from ..services import cdt_dns_service

    record = db.get(models.DnsRecord, record_id)
    if record is None:
        return err(7001, "记录不存在", status=404)
    kind = (body.target_kind or "").strip()
    target_id = (body.target_id or "").strip()
    if kind == "":
        # 解除绑定：目标与租户一并清空，同步状态保留作历史。
        record.target_kind = ""
        record.target_id = ""
        record.tenant_id = None
        db.commit()
        write_log(db, _user.id, "dns.binding_cleared", f"DNS 记录 {record.name} 已解除 DDNS 绑定")
        return ok({**_to_out(record), "note": "绑定已解除，对账不再碰这条记录"})
    if kind not in cdt_dns_service.CREATABLE_TARGET_KINDS:
        return err(7005, f"绑定类型 {kind or '（空）'} 暂不支持", status=400)
    if not target_id or body.tenant_id is None:
        return err(7005, "绑定目标须同时提供 tenant_id 与 target_id", status=400)
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(3004, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "oci") != "aliyun":
        return err(3002, "绑定目标只支持阿里云租户", status=400)
    if kind == "balance":
        # 校验均衡组真实存在且归属该租户（不存在直接拒绝，不建悬空绑定）。
        bgroup = db.get(models.BalanceGroup, int(target_id)) if target_id.isdigit() else None
        if bgroup is None or bgroup.tenant_id != body.tenant_id:
            return err(3004, f"均衡组不存在：{target_id}", status=404)
        record.target_kind = kind
        record.target_id = target_id
        record.tenant_id = body.tenant_id
        db.commit()
        write_log(db, _user.id, "dns.binding_set",
                  f"DNS 记录 {record.name} 已绑定均衡组 {bgroup.name}（{target_id}，租户 {tenant.name}）")
        return ok({**_to_out(record), "note": f"已绑定均衡组 {bgroup.name}"})
    if kind == "group":
        # 校验换班组真实存在且属于该租户（不存在直接拒绝，不建悬空绑定）。
        group = db.get(models.ShiftGroup, int(target_id)) if target_id.isdigit() else None
        if group is None or group.tenant_id != body.tenant_id:
            return err(3004, f"换班组不存在：{target_id}", status=404)
        record.target_kind = kind
        record.target_id = target_id
        record.tenant_id = body.tenant_id
        db.commit()
        write_log(db, _user.id, "dns.binding_set",
                  f"DNS 记录 {record.name} 已绑定换班组 {group.name}（{target_id}，租户 {tenant.name}）")
        return ok({**_to_out(record), "note": f"已绑定换班组 {group.name}"})
    # 校验目标真实存在：实例须在该租户下查得到（不存在直接拒绝，不建悬空绑定）。
    try:
        provider = get_provider(tenant)
        inst = provider.get_instance(target_id)
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    record.target_kind = kind
    record.target_id = target_id
    record.tenant_id = body.tenant_id
    db.commit()
    write_log(db, _user.id, "dns.binding_set",
              f"DNS 记录 {record.name} 已绑定保活实例 {inst.name}（{target_id}，租户 {tenant.name}）")
    return ok({**_to_out(record), "note": f"已绑定保活实例 {inst.name}"})


@router.post("/records/{record_id}/sync", summary="手动同步单条记录到 Cloudflare")
def sync_record(record_id: int, db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    record = db.get(models.DnsRecord, record_id)
    if record is None:
        return err(7001, "记录不存在", status=404)
    try:
        cloudflare_service.sync_record_to_cloudflare(db, record)
    except ValueError as exc:
        return err(7003, str(exc), status=400)
    except CloudflareApiError as exc:
        return err(7002, f"Cloudflare 同步失败：{exc}", status=502)
    # 手动同步成功同样记 DDNS 同步态（last_at = 本次真正改写的时间）。
    from datetime import datetime

    record.last_ip = record.content or ""
    record.last_at = datetime.now()
    record.last_status = "synced"
    record.last_error = None
    db.commit()
    return ok({**_to_out(record), "note": "已同步到 Cloudflare"})


@router.post("/records/pull", summary="从 Cloudflare 拉取 zone 记录并落库（按 name+type 去重）")
def pull_records(body: PullIn, db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    try:
        remote = cloudflare_service.fetch_remote_records(db, body.zone_name)
    except ValueError as exc:
        return err(7003, str(exc), status=400)
    except CloudflareApiError as exc:
        return err(7002, f"拉取失败：{exc}", status=502)
    created, updated = 0, 0
    for item in remote:
        local = (
            db.query(models.DnsRecord)
            .filter(
                models.DnsRecord.zone_name == item["zone_name"],
                models.DnsRecord.name == item["name"],
                models.DnsRecord.type == item["type"],
            )
            .first()
        )
        if local is None:
            db.add(models.DnsRecord(**item))
            created += 1
        else:
            local.content = item["content"]
            local.ttl = item["ttl"]
            local.proxied = item["proxied"]
            local.cf_record_id = item["cf_record_id"]
            updated += 1
    db.commit()
    return ok({"pulled": len(remote), "created": created, "updated": updated})


@router.post("/records/{record_id}/sync-after-ip-change", summary="换 IP 后更新 DNS（本地 + 同步 Cloudflare）")
def sync_after_ip_change(
    record_id: int,
    body: SyncIpIn,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    """换 IP worker 的联动入口：本地更新 content 后同步到 Cloudflare。"""
    record = db.get(models.DnsRecord, record_id)
    if record is None:
        return err(7001, "记录不存在", status=404)
    record.content = body.new_ip
    db.commit()
    fail = _try_sync(db, record)
    note = "已同步到 Cloudflare" if fail is None else f"已更新本地，同步到 Cloudflare 失败：{fail}"
    if fail is None:
        # 同步成功记 DDNS 同步态（与手动同步同一口径）。
        from datetime import datetime

        record.last_ip = record.content or ""
        record.last_at = datetime.now()
        record.last_status = "synced"
        record.last_error = None
        db.commit()
    return ok({**_to_out(record), "note": note})


@router.get("/settings/cloudflare", summary="Cloudflare Token 配置状态（不回显 token）")
def cf_status(db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    return ok({"configured": cloudflare_service.has_token(db)})


@router.put("/settings/cloudflare", summary="保存 Cloudflare API Token（加密存储）")
def cf_save_token(body: CloudflareTokenIn, db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    token = (body.api_token or "").strip()
    if not token:
        return err(7004, "api_token 不能为空", status=400)
    cloudflare_service.set_token(db, token)
    return ok({"configured": True}, msg="Token 已保存（加密存储）")
