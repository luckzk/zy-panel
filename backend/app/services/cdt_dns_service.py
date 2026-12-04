"""CDT DDNS 对账服务：DNS 记录绑定目标 + 定时对账 + 关键时刻强制核查。

设计要点（对照参考实现 cdt-management 的 dns.py / ddns.py，按 zy-panel
现有风格重写，只保留语义）：
- 绑定必须显式：一目标可挂多条记录，一记录只属于一个目标，无默认兜底。
- 对账每轮只比对目标期望 IP 与 last_ip：稳定状态零 Cloudflare 请求。
  last_at 的语义是“上次真正改写记录的时间”，IP 没变时不刷新。
- 失败冷却 120 秒；失败只在“首次进入失败态 / 失败原因变化”时写一次审计，
  同类失败不刷屏（简化版事件处理，不另建事件表）。
- 强制核查（verify=True）：先读 Cloudflare 远端真实值，一致就跳过 PUT。
- 换班期间巡检让位（Batch 5）：组有进行中换班时 15 分钟内不动其记录，交给换班
  结算统一改；超 15 分钟视为卡死，由巡检接手。强制核查不受此限。
"""
import ipaddress
import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..db import models
from ..db.session import SessionLocal
from ..providers import get_provider
from ..providers.base import ProviderError, ProviderStatus
from . import cloudflare_service
from .cloudflare_service import CloudflareApiError

log = logging.getLogger(__name__)

# 绑定目标类型：'' 未绑定 / 'server' 保活实例 / 'group' 换班组 / 'balance' 均衡组
TARGET_KIND_UNBOUND = ""
TARGET_KIND_SERVER = "server"
TARGET_KIND_GROUP = "group"
TARGET_KIND_BALANCE = "balance"

TARGET_KIND_LABELS = {
    TARGET_KIND_UNBOUND: "未绑定",
    TARGET_KIND_SERVER: "保活实例",
    TARGET_KIND_GROUP: "换班组",
    TARGET_KIND_BALANCE: "均衡组",
}

# 本批可创建的绑定类型：'server' / 'group' / 'balance' 均已可建
CREATABLE_TARGET_KINDS = (TARGET_KIND_SERVER, TARGET_KIND_GROUP, TARGET_KIND_BALANCE)

# 换班期间巡检让位时长（秒）：组有进行中换班时，对账 15 分钟内不动其记录，
# 交给换班结算统一改；超 15 分钟视为卡死，由巡检接手。
SHIFT_DNS_HOLD_SEC = 900

# 同步状态码（last_status）
STATUS_SYNCED = "synced"      # 已同步
STATUS_SKIPPED = "skipped"    # 本轮跳过（目标未运行 / 无公网 IP 等）
STATUS_FAILED = "failed"      # 同步失败
STATUS_DISABLED = "disabled"  # 未启用（未配置 Token 等）

# 失败重试冷却（秒）：刚失败过的记录先冷静一会儿，坏记录每轮重试只会拖长巡检
RETRY_COOLDOWN_SEC = 120

# IPv4 公网地址判定：is_global 为 False 的一律视为无效（私网/保留地址不写 DNS）
# 注意：ipaddress 对 100.64.0.0/10（CGNAT）等 is_global 也为 False，符合“不写 DNS”要求。


def _is_public_ipv4(ip: str | None) -> bool:
    if not ip:
        return False
    try:
        return ipaddress.ip_address(ip.strip()).is_global
    except ValueError:
        return False


def _target_label(record: models.DnsRecord) -> str:
    kind = record.target_kind or ""
    if kind == TARGET_KIND_SERVER:
        return f"保活实例 {record.target_id}"
    if kind == TARGET_KIND_GROUP:
        return f"换班组 {record.target_id}"
    if kind == TARGET_KIND_BALANCE:
        return f"均衡组 {record.target_id}"
    return "未绑定"


def _region_of_instance(db: Session, tenant_id: int, instance_id: str) -> str | None:
    """实例所在地域：从保活/换班/均衡的行配置里找（行建好时存了地域）。

    找不到行（实例未进任何流程）返回 None，调用方回落到租户默认地域。
    """
    row = (
        db.query(models.Keepalive)
        .filter(models.Keepalive.tenant_id == tenant_id,
                models.Keepalive.instance_id == instance_id)
        .first()
    )
    if row is not None:
        return row.region_id
    row = (
        db.query(models.ShiftMember)
        .join(models.ShiftGroup, models.ShiftMember.group_id == models.ShiftGroup.id)
        .filter(models.ShiftGroup.tenant_id == tenant_id,
                models.ShiftMember.instance_id == instance_id)
        .first()
    )
    if row is not None:
        return row.region_id
    row = (
        db.query(models.BalanceMember)
        .filter(models.BalanceMember.tenant_id == tenant_id,
                models.BalanceMember.instance_id == instance_id)
        .first()
    )
    if row is not None:
        return row.region_id
    return None


def _member_region(db: Session, model, group_id: int, instance_id: str) -> str | None:
    """组内成员所在地域（成员行建好时存了地域），找不到返回 None。"""
    row = (
        db.query(model)
        .filter(model.group_id == group_id, model.instance_id == instance_id)
        .first()
    )
    return getattr(row, "region_id", None) if row is not None else None


def resolve_expected_ip(db: Session, record: models.DnsRecord, provider=None) -> tuple[str | None, str]:
    """解析记录绑定目标的期望 IP。(ip, 原因说明），拿不到返回 (None, 原因）。

    'server'：目标实例须 Running 且有公网 IPv4（EIP 优先，否则首个公网 IP，
    由 provider 的 _to_instance 归一化保证）。非 Running / 无公网 IP 一律跳过，
    不碰记录。'group'：换班组此刻的实际当班实例（走 cdt_shift_service 的
    actual_duty，含故障转移/手动覆盖），同样须 Running 且有公网 IPv4。
    """
    kind = record.target_kind or ""
    if not kind:
        return None, "未绑定目标"
    if kind == TARGET_KIND_BALANCE:
        # 延迟导入：均衡服务反向依赖本模块（结算时强制核查），顶层互引会循环。
        from . import cdt_balance_service
        try:
            group_id = int(record.target_id)
        except (TypeError, ValueError):
            return None, "均衡组 ID 非法"
        group = db.get(models.BalanceGroup, group_id)
        if group is None:
            return None, "均衡组不存在"
        if not group.enabled:
            return None, "均衡组已停用"
        running_id, running_tenant_id, reason = cdt_balance_service.current_running_instance(db, group)
        if running_id is None:
            return None, reason or "均衡组内无在跑成员"
        tenant = db.get(models.Tenant, running_tenant_id) if running_tenant_id else None
        if tenant is None:
            return None, "绑定租户不存在"
        if (getattr(tenant, "provider", None) or "oci") != "aliyun":
            return None, "绑定目标只支持阿里云实例"
        try:
            provider = provider or get_provider(tenant)
            inst = provider.get_instance(
                running_id,
                region_id=_member_region(db, models.BalanceMember, group_id, running_id))
        except ProviderError as exc:
            return None, f"在跑实例查询失败：{exc.message}"
        except Exception as exc:  # noqa: BLE001 provider 初始化等异常也只当跳过
            return None, f"在跑实例查询失败：{exc}"
        if inst.status != ProviderStatus.RUNNING:
            return None, f"在跑实例未运行（{inst.status.value}）"
        if not _is_public_ipv4(inst.public_ip):
            return None, "在跑实例无公网 IPv4"
        return str(inst.public_ip).strip(), ""
    if kind == TARGET_KIND_GROUP:
        # 延迟导入：换班服务反向依赖本模块（结算时强制核查），顶层互引会循环。
        from . import cdt_shift_service
        try:
            group_id = int(record.target_id)
        except (TypeError, ValueError):
            return None, "换班组 ID 非法"
        group = db.get(models.ShiftGroup, group_id)
        if group is None:
            return None, "换班组不存在"
        if not group.enabled:
            return None, "换班组已停用"
        tenant = db.get(models.Tenant, group.tenant_id) if group.tenant_id else None
        if tenant is None:
            return None, "绑定租户不存在"
        if (getattr(tenant, "provider", None) or "oci") != "aliyun":
            return None, "绑定目标只支持阿里云实例"
        duty_id, reason = cdt_shift_service.current_duty_instance(db, group)
        if duty_id is None:
            return None, reason or "换班组无当班实例"
        try:
            provider = provider or get_provider(tenant)
            inst = provider.get_instance(
                duty_id,
                region_id=_member_region(db, models.ShiftMember, group_id, duty_id))
        except ProviderError as exc:
            return None, f"当班实例查询失败：{exc.message}"
        except Exception as exc:  # noqa: BLE001 provider 初始化等异常也只当跳过
            return None, f"当班实例查询失败：{exc}"
        if inst.status != ProviderStatus.RUNNING:
            return None, f"当班实例未运行（{inst.status.value}）"
        if not _is_public_ipv4(inst.public_ip):
            return None, "当班实例无公网 IPv4"
        return str(inst.public_ip).strip(), ""
    if kind != TARGET_KIND_SERVER:
        return None, f"未知绑定类型：{kind}"
    tenant = db.get(models.Tenant, record.tenant_id) if record.tenant_id else None
    if tenant is None:
        return None, "绑定租户不存在"
    if (getattr(tenant, "provider", None) or "oci") != "aliyun":
        return None, "绑定目标只支持阿里云实例"
    try:
        provider = provider or get_provider(tenant)
        inst = provider.get_instance(
            record.target_id,
            region_id=_region_of_instance(db, tenant.id, record.target_id))
    except ProviderError as exc:
        return None, f"实例查询失败：{exc.message}"
    except Exception as exc:  # noqa: BLE001 provider 初始化等异常也只当跳过
        return None, f"实例查询失败：{exc}"
    if inst.status != ProviderStatus.RUNNING:
        return None, f"实例未运行（{inst.status.value}）"
    if not _is_public_ipv4(inst.public_ip):
        return None, "实例无公网 IPv4"
    return str(inst.public_ip).strip(), ""


def _mark_failed(db: Session, record: models.DnsRecord, error: str, now: datetime) -> None:
    """记失败态：失败原因变化 / 首次进入失败态时写一次审计，同类失败不刷屏。"""
    error = error[:500]
    changed = record.last_status != STATUS_FAILED or (record.last_error or "") != error
    record.last_status = STATUS_FAILED
    record.last_error = error
    record.last_failed_at = now
    db.commit()
    if changed:
        write_log(db, None, "aliyun.cdt_dns_sync_failed",
                  f"CDT DDNS：{record.name} 同步失败（目标：{_target_label(record)}）：{error}")


def _remote_content(db: Session, record: models.DnsRecord) -> str | None:
    """读 Cloudflare 远端真实值（只读）。找不到记录返回 None。"""
    remote = cloudflare_service.fetch_remote_records(db, record.zone_name)
    for item in remote:
        if item["name"] == record.name and item["type"] == record.type:
            return item.get("content") or ""
    return None


def _shift_hold_active(db: Session, record: models.DnsRecord, now: datetime) -> tuple[bool, str]:
    """换班期间巡检让位：记录绑定的换班组有进行中的换班（run phase 为
    pending/switching/failover/manual）且开始不足 15 分钟时，对账不动这条记录，
    交给换班结算统一改；超 15 分钟视为卡死，由巡检接手。返回 (是否让位, 原因）。

    注意：换班组绑定的记录，target_id 是组 ID（字符串形式的整数）。
    """
    if (record.target_kind or "") != TARGET_KIND_GROUP:
        return False, ""
    try:
        group_id = int(record.target_id)
    except (TypeError, ValueError):
        return False, ""
    # 延迟导入：换班服务反向依赖本模块，顶层互引会循环。
    from . import cdt_shift_service
    run = (
        db.query(models.ShiftRun)
        .filter(models.ShiftRun.group_id == group_id,
                models.ShiftRun.phase.in_(cdt_shift_service.OPEN_RUN_PHASES))
        .order_by(models.ShiftRun.slot.desc())
        .first()
    )
    if run is None:
        return False, ""
    age = int(now.timestamp()) - (run.started_at or 0)
    if age < SHIFT_DNS_HOLD_SEC:
        return True, f"换班进行中（已 {age} 秒），巡检让位，交给换班结算统一改"
    return False, ""


def reconcile_record(db: Session, record: models.DnsRecord, provider=None,
                     *, force_verify: bool = False, now: datetime | None = None) -> dict:
    """单条记录一轮对账。返回 {"record_id", "action", "detail"}。

    action：unchanged（IP 未变，零请求）/ synced（已改写）/ verified（强制核查
    确认远端已一致，未发 PUT）/ skipped（目标未运行/无 IP 等）/ cooldown（失败
    冷却中）/ failed（同步失败）/ disabled（未配置 Token）/ unbound（未绑定）
    / held（换班进行中，巡检让位）。
    """
    now = now or datetime.now()
    result: dict = {"record_id": record.id, "name": record.name, "action": "skipped", "detail": ""}
    if not (record.target_kind or ""):
        result["action"] = "unbound"
        return result

    # 换班期间巡检让位（Batch 5）：组有进行中换班时 15 分钟内不动记录。
    # 强制核查（换班结算时调用）不受此限——结算那一刻换班已经收尾。
    if not force_verify:
        held, hold_reason = _shift_hold_active(db, record, now)
        if held:
            result["action"] = "held"
            result["detail"] = hold_reason
            return result

    expected, reason = resolve_expected_ip(db, record, provider)
    if expected is None:
        # 目标拿不到 IP：只记跳过态，不碰 last_ip / last_at。
        if record.last_status != STATUS_SKIPPED or (record.last_error or "") != reason:
            record.last_status = STATUS_SKIPPED
            record.last_error = reason[:500]
            db.commit()
        result["detail"] = reason
        return result

    # 稳定态：期望 IP 与上次成功值一致且上次是同步成功——零请求，直接返回。
    if (not force_verify and expected == (record.last_ip or "")
            and record.last_status == STATUS_SYNCED):
        result["action"] = "unchanged"
        return result

    # 失败冷却：手动强制核查不受此限。
    if (not force_verify and record.last_status == STATUS_FAILED
            and record.last_failed_at is not None
            and (now - record.last_failed_at).total_seconds() < RETRY_COOLDOWN_SEC):
        result["action"] = "cooldown"
        result["detail"] = f"失败冷却中（{RETRY_COOLDOWN_SEC} 秒）"
        return result

    # 强制核查：先读远端真实值，一致就跳过 PUT（last_at 不刷新）。
    if force_verify:
        try:
            remote = _remote_content(db, record)
        except ValueError as exc:  # 未配置 Token
            record.last_status = STATUS_DISABLED
            record.last_error = str(exc)[:500]
            db.commit()
            result["action"] = "disabled"
            result["detail"] = str(exc)
            return result
        except (CloudflareApiError, Exception) as exc:  # noqa: BLE001 读远端失败按同步失败记
            _mark_failed(db, record, f"读取远端记录失败：{exc}", now)
            result["action"] = "failed"
            result["detail"] = str(exc)
            return result
        if remote is not None and remote == expected:
            if record.last_ip != expected:
                record.last_ip = expected
            record.last_status = STATUS_SYNCED
            record.last_error = None
            db.commit()
            result["action"] = "verified"
            result["detail"] = "远端已一致，未改写"
            return result
        # 远端不存在或不一致：落到下面的同步分支。

    # 同步分支：本地 content 先写期望 IP 再调 Cloudflare；失败则还原本地值，
    # 保证本地镜像与远端实际值一致（不把没写上去的 IP 记成本地值）。
    if not cloudflare_service.has_token(db):
        record.last_status = STATUS_DISABLED
        record.last_error = "未配置 Cloudflare API Token"
        db.commit()
        result["action"] = "disabled"
        result["detail"] = "未配置 Cloudflare API Token"
        return result
    old_content = record.content
    record.content = expected
    try:
        cloudflare_service.sync_record_to_cloudflare(db, record)
    except (CloudflareApiError, ValueError, Exception) as exc:  # noqa: BLE001 同步失败记失败态
        record.content = old_content
        _mark_failed(db, record, f"同步到 Cloudflare 失败：{exc}", now)
        result["action"] = "failed"
        result["detail"] = str(exc)
        return result
    record.last_ip = expected
    record.last_at = now
    record.last_status = STATUS_SYNCED
    record.last_error = None
    db.commit()
    result["action"] = "synced"
    result["detail"] = f"{record.last_ip} 已写入"
    log.info("CDT DDNS：%s 已同步到 %s", record.name, expected)
    return result


def reconcile_all_dns() -> dict:
    """全部已绑定记录一轮对账（worker 入口）。单租户失败不掀翻整轮。"""
    db = SessionLocal()
    try:
        records = (
            db.query(models.DnsRecord)
            .filter(models.DnsRecord.target_kind != "")
            .order_by(models.DnsRecord.id.asc())
            .all()
        )
        if not records:
            return {"checked": 0}
        # 按租户分组：每个租户只建一次 provider。
        by_tenant: dict[int | None, list[models.DnsRecord]] = {}
        for r in records:
            by_tenant.setdefault(r.tenant_id, []).append(r)
        summary: dict = {"checked": 0, "unchanged": 0, "synced": 0,
                         "skipped": 0, "failed": 0, "cooldown": 0, "disabled": 0}
        for tenant_id, group in by_tenant.items():
            provider = None
            tenant = db.get(models.Tenant, tenant_id) if tenant_id else None
            if tenant is not None:
                try:
                    provider = get_provider(tenant)
                except ProviderError as exc:
                    log.warning("CDT DDNS：租户 provider 初始化失败 tenant_id=%s: %s",
                                tenant_id, exc.message)
                    provider = None
            for record in group:
                summary["checked"] += 1
                try:
                    res = reconcile_record(db, record, provider)
                except Exception:  # noqa: BLE001 单条异常不掀翻整轮
                    log.exception("CDT DDNS 单条对账异常 record_id=%s", record.id)
                    summary["failed"] += 1
                    continue
                action = res["action"]
                if action in summary:
                    summary[action] += 1
        return summary
    finally:
        db.close()


def force_verify_dns_for_instance(tenant_id: int, instance_id: str) -> dict:
    """关键时刻强制核查（verify=True）：手动开机 / 保活拉起后调用。

    对该实例绑定的全部记录读一次 Cloudflare 真实值，一致跳过 PUT。
    Best-effort：任何异常只记日志，绝不影响电源操作本身。
    """
    db = SessionLocal()
    try:
        records = (
            db.query(models.DnsRecord)
            .filter(models.DnsRecord.target_kind == TARGET_KIND_SERVER,
                    models.DnsRecord.target_id == instance_id,
                    models.DnsRecord.tenant_id == tenant_id)
            .all()
        )
        if not records:
            return {"checked": 0}
        tenant = db.get(models.Tenant, tenant_id)
        provider = None
        if tenant is not None:
            try:
                provider = get_provider(tenant)
            except ProviderError as exc:
                log.warning("CDT DDNS 强制核查：provider 初始化失败 tenant_id=%s: %s",
                            tenant_id, exc.message)
        summary: dict = {"checked": 0, "verified": 0, "synced": 0, "skipped": 0, "failed": 0}
        for record in records:
            summary["checked"] += 1
            try:
                res = reconcile_record(db, record, provider, force_verify=True)
            except Exception:  # noqa: BLE001 核查失败只记日志
                log.exception("CDT DDNS 强制核查异常 record_id=%s", record.id)
                summary["failed"] += 1
                continue
            if res["action"] in summary:
                summary[res["action"]] += 1
        return summary
    finally:
        db.close()


def force_verify_dns_for_group(group_id: int) -> dict:
    """换班结算后强制核查（verify=True）：组绑定的全部记录读一次 Cloudflare
    真实值，一致跳过 PUT。换班结算时调用（此时班次已 settled，不受换班让位限制）。

    Best-effort：任何异常只记日志，绝不影响换班流程本身。
    """
    return _force_verify_dns_for_target(TARGET_KIND_GROUP, str(group_id))


def force_verify_dns_for_balance(group_id: int) -> dict:
    """均衡结算后强制核查（verify=True）：组绑定的全部记录读一次 Cloudflare
    真实值，一致跳过 PUT。均衡结算时调用。

    Best-effort：任何异常只记日志，绝不影响均衡流程本身。
    """
    return _force_verify_dns_for_target(TARGET_KIND_BALANCE, str(group_id))


def _force_verify_dns_for_target(target_kind: str, target_id: str) -> dict:
    db = SessionLocal()
    try:
        records = (
            db.query(models.DnsRecord)
            .filter(models.DnsRecord.target_kind == target_kind,
                    models.DnsRecord.target_id == target_id)
            .all()
        )
        if not records:
            return {"checked": 0}
        tenant_id = records[0].tenant_id
        tenant = db.get(models.Tenant, tenant_id) if tenant_id else None
        provider = None
        if tenant is not None:
            try:
                provider = get_provider(tenant)
            except ProviderError as exc:
                log.warning("CDT DDNS 强制核查：provider 初始化失败 tenant_id=%s: %s",
                            tenant_id, exc.message)
        summary: dict = {"checked": 0, "verified": 0, "synced": 0, "skipped": 0, "failed": 0}
        for record in records:
            summary["checked"] += 1
            try:
                res = reconcile_record(db, record, provider, force_verify=True)
            except Exception:  # noqa: BLE001 核查失败只记日志
                log.exception("CDT DDNS 强制核查异常 record_id=%s", record.id)
                summary["failed"] += 1
                continue
            if res["action"] in summary:
                summary[res["action"]] += 1
        return summary
    finally:
        db.close()
