"""CDT 流量保护服务：阈值判定、超限停机、恢复清除、手动开机守卫。

设计要点（对照参考实现 cdt-management 的 _resolve_empty_traffic / _limit_stop_server，
按 zy-panel 现有风格重写，只保留语义）：
- 流量是账号级（同池共享），阈值是每实例各配各的；判定时都拿账号当月累计用量比。
- 读不到流量永远不算超限（fail-safe）：绝不拿未知数据停机，也绝不拿未知数据拦开机。
- 空读数兜底：本计费月内曾经拿到过读数、这次空了，沿用库里旧值判定；
  新计费月首天空明细属正常，按 0 处理。判定用的值只在 worker 内部复用，
  /cdt-traffic 接口仍如实报“不可用”，不改展示语义。
- 超限标记持久化在 cdt_protection.over_limit（重启不丢），置位期间不再重复停机；
  流量回落后清除标记，只记审计，不自动开机（保活是下一批的事）。
"""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..db import models
from ..db.session import SessionLocal
from ..providers import get_provider
from ..providers.aliyun import CDT_POOL_LABELS, CDT_POOL_QUOTAS, cdt_pool_of
from ..providers.base import ProviderError, ProviderStatus
from .notification_service import send_to_all

log = logging.getLogger(__name__)

# 默认阈值 = 配额的 90%（与参考实现一致）
DEFAULT_THRESHOLD_PCT = 0.90

# 计费月按阿里云账单口径算，固定 UTC+8（跟部署机器时区无关）
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def default_threshold_gb(quota_gb: float) -> float:
    """默认阈值：配额的 90%"""
    return round(quota_gb * DEFAULT_THRESHOLD_PCT, 2)


def effective_threshold(row: models.CdtProtection | None, quota_gb: float) -> float:
    """实例的实际生效阈值：存了合法值就用存的值，否则回落到默认。

    防御性纠正：库里若出现 <=0 或 >配额的脏值（比如配额下调后旧阈值越界），
    一律按默认阈值算，不让脏数据把保护悄悄关掉或提前触发。
    """
    if row is not None and row.threshold_gb is not None:
        t = float(row.threshold_gb)
        if 0 < t <= quota_gb:
            return t
    return default_threshold_gb(quota_gb)


def _month_key(dt: datetime) -> str:
    """计费月（YYYY-MM，上海时区）。sampled_at 是 naive（服务器本地时钟），
    astimezone 对 naive 按系统本地时区解释再转上海，两边时钟一致即可比。"""
    return dt.astimezone(_SHANGHAI).strftime("%Y-%m")


def resolve_cdt_traffic(db: Session, tenant_id: int, pool: str) -> dict:
    """空读数兜底：返回本轮判定该用的流量值（GB）。

    - 最新采样可用：直接用最新值（source=live）。
    - 最新采样不可用，但本计费月内曾经拿到过可用读数：沿用库里最新可用值
      （source=reused）。同月累计流量只会涨，空读数只能是接口抖动/丢数据，
      绝不当成 0，否则已超限的机器会被判成“没超限”又拉起来。
    - 本计费月从无可用读数：按 0 处理（source=new_month_zero）。新计费月
      首天空明细是正常的（当月还没跑流量），照常放行，不会把机器卡在月初。
    返回 {used_gb, source, sampled_at, note}。判定只用 used_gb；展示层仍以
    cdt_traffic_samples 的 available 为准，本函数不改任何展示语义。
    """
    current_month = datetime.now(_SHANGHAI).strftime("%Y-%m")
    latest = (
        db.query(models.CdtTrafficSample)
        .filter(models.CdtTrafficSample.tenant_id == tenant_id,
                models.CdtTrafficSample.pool == pool)
        .order_by(models.CdtTrafficSample.id.desc())
        .first()
    )
    if latest is not None and latest.available and latest.used_gb is not None:
        return {"used_gb": float(latest.used_gb), "source": "live",
                "sampled_at": latest.sampled_at, "note": ""}
    usable = (
        db.query(models.CdtTrafficSample)
        .filter(models.CdtTrafficSample.tenant_id == tenant_id,
                models.CdtTrafficSample.pool == pool,
                models.CdtTrafficSample.available.is_(True),
                models.CdtTrafficSample.used_gb.isnot(None))
        .order_by(models.CdtTrafficSample.id.desc())
        .first()
    )
    if usable is not None and usable.sampled_at is not None \
            and _month_key(usable.sampled_at) == current_month:
        return {"used_gb": float(usable.used_gb), "source": "reused",
                "sampled_at": usable.sampled_at,
                "note": f"本次采样无流量明细，沿用本月 {usable.sampled_at} 的读数判定，不按 0 处理"}
    return {"used_gb": 0.0, "source": "new_month_zero", "sampled_at": None,
            "note": "本计费月暂无可用读数，按 0 判定（新计费月初空明细属正常）"}


def get_or_create_row(db: Session, tenant_id: int, instance_id: str,
                      instance_name: str = "") -> models.CdtProtection:
    """取保护行，没有就建一行默认配置（启用、默认阈值）。"""
    row = (
        db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant_id,
                models.CdtProtection.instance_id == instance_id)
        .first()
    )
    if row is None:
        row = models.CdtProtection(
            tenant_id=tenant_id, instance_id=instance_id,
            instance_name=instance_name or instance_id,
        )
        db.add(row)
        db.flush()
    return row


def judge_over_limit(used_gb: float, threshold_gb: float) -> bool:
    """超限判定：已用 >= 阈值。"""
    return used_gb >= threshold_gb


def _notify_limit_stop(tenant: models.Tenant, instance_name: str, instance_id: str,
                       used_gb: float, threshold_gb: float, quota_gb: float,
                       stop_mode: str | None, already_stopped: bool) -> None:
    """超限停机通知（Telegram + 邮件扇出）。通知失败只记日志，不影响保护流程。"""
    if already_stopped:
        action = "实例已处于停机状态，仅标记超限，不再重复下发停机指令"
    elif stop_mode == "StopCharging":
        action = "已按节省停机（停机不收费）停机"
    else:
        action = f"已按普通停机停机（实际模式：{stop_mode}）"
    title = "CDT 流量超限停机"
    body = (
        f"租户：{tenant.name}\n"
        f"实例：{instance_name}（{instance_id}）\n"
        f"当月已用流量：{used_gb:.2f} GB（阈值 {threshold_gb:.2f} GB，配额 {quota_gb:.0f} GB）\n"
        f"处理：{action}\n"
        "流量回落到阈值以下后标记自动清除，届时可手动开机（不会自动开机）"
    )
    try:
        send_to_all(title, body, event="limit_stop")
    except Exception:  # noqa: BLE001 通知失败不影响保护流程
        log.warning("CDT 超限停机通知发送异常 tenant_id=%s", tenant.id, exc_info=True)


def _limit_stop_instance(db: Session, tenant: models.Tenant, provider,
                         inst, row: models.CdtProtection,
                         used_gb: float, threshold_gb: float, quota_gb: float,
                         now: datetime) -> str:
    """单台超限处理：停机一次 + 置位 + 审计 + 通知。返回 stopped / already_stopped / failed。

    停机失败时不置位，下轮重试；已物理停机的不重发指令，只置位。
    调用方负责 commit。
    """
    stopped_states = {ProviderStatus.STOPPED, ProviderStatus.STOPPING, ProviderStatus.TERMINATED}
    if inst.status in stopped_states:
        row.over_limit = True
        row.over_limit_at = now
        row.last_stop_mode = None
        row.last_error = None
        write_log(db, None, "aliyun.cdt_limit_stop",
                  f"CDT 流量保护：{inst.name}（{inst.id}）当月已用 {used_gb:.2f} GB ≥ 阈值 "
                  f"{threshold_gb:.2f} GB（配额 {quota_gb:.0f} GB），实例已处于停机状态，仅标记超限")
        _notify_limit_stop(tenant, inst.name, inst.id, used_gb, threshold_gb, quota_gb,
                           stop_mode=None, already_stopped=True)
        return "already_stopped"
    try:
        mode = provider.stop_instance_with_fallback(inst.id)
    except ProviderError as exc:
        row.last_error = f"停机失败：{exc.message}"[:300]
        log.warning("CDT 保护停机失败 tenant_id=%s instance=%s: %s", tenant.id, inst.id, exc.message)
        return "failed"
    row.over_limit = True
    row.over_limit_at = now
    row.last_stop_mode = mode
    row.last_error = None
    mode_label = "节省停机（停机不收费）" if mode == "StopCharging" else "普通停机"
    write_log(db, None, "aliyun.cdt_limit_stop",
              f"CDT 流量保护：{inst.name}（{inst.id}）当月已用 {used_gb:.2f} GB ≥ 阈值 "
              f"{threshold_gb:.2f} GB（配额 {quota_gb:.0f} GB），已按{mode_label}停机")
    _notify_limit_stop(tenant, inst.name, inst.id, used_gb, threshold_gb, quota_gb,
                       stop_mode=mode, already_stopped=False)
    log.info("CDT 保护停机 tenant_id=%s instance=%s mode=%s used=%.2fGB threshold=%.2fGB",
             tenant.id, inst.id, mode, used_gb, threshold_gb)
    return "stopped"


def run_protection_for_tenant(tenant_id: int) -> dict:
    """单租户一轮保护检查（同步函数，worker 经 to_thread 调用）。

    流程：解析当月流量（带空读数兜底）→ 拉实例列表 → 逐台判定：
    超限且未标记 → 停机并置位；未超限但已标记 → 清除标记（只记审计，不自动开机）；
    已标记且仍超限 → 什么都不做。所有实例在当前阶段都是“闲散”（无保活/换班组），
    保护覆盖全部实例。返回本轮小结。
    """
    db = SessionLocal()
    try:
        tenant = db.get(models.Tenant, tenant_id)
        if tenant is None:
            return {"tenant_id": tenant_id, "skipped": "tenant not found"}
        try:
            provider = get_provider(tenant)
        except ProviderError as exc:
            log.warning("CDT 保护：租户 provider 初始化失败 tenant_id=%s: %s", tenant_id, exc.message)
            return {"tenant_id": tenant_id, "skipped": exc.message}
        pool = cdt_pool_of(tenant.region or "")
        quota = CDT_POOL_QUOTAS[pool]
        resolved = resolve_cdt_traffic(db, tenant_id, pool)
        used = resolved["used_gb"]
        if resolved["source"] == "reused":
            log.warning("CDT 保护 tenant_id=%s：%s", tenant_id, resolved["note"])
        try:
            instances = provider.list_instances()
        except ProviderError as exc:
            log.warning("CDT 保护：实例列表查询失败 tenant_id=%s: %s", tenant_id, exc.message)
            return {"tenant_id": tenant_id, "skipped": exc.message}
        now = datetime.now()
        summary = {"tenant_id": tenant_id, "pool": pool, "used_gb": used,
                   "source": resolved["source"], "checked": 0, "stopped": 0,
                   "already_stopped": 0, "failed": 0, "recovered": 0}
        for inst in instances:
            row = get_or_create_row(db, tenant_id, inst.id, inst.name)
            row.instance_name = inst.name
            row.last_checked_at = now
            row.last_used_gb = used
            if not row.enabled:
                row.last_error = None
                db.commit()
                continue
            threshold = effective_threshold(row, quota)
            summary["checked"] += 1
            if judge_over_limit(used, threshold):
                if row.over_limit:
                    db.commit()
                    continue
                result = _limit_stop_instance(db, tenant, provider, inst, row,
                                              used, threshold, quota, now)
                summary["stopped" if result == "stopped" else
                        "already_stopped" if result == "already_stopped" else "failed"] += 1
            else:
                if row.over_limit:
                    row.over_limit = False
                    row.over_limit_at = None
                    row.last_stop_mode = None
                    write_log(db, None, "aliyun.cdt_limit_recovered",
                              f"CDT 流量保护：{inst.name}（{inst.id}）流量已回落到 {used:.2f} GB"
                              f"（阈值 {threshold:.2f} GB），超限标记已清除，允许再次开机（不会自动开机）")
                    log.info("CDT 保护恢复 tenant_id=%s instance=%s used=%.2fGB threshold=%.2fGB",
                             tenant_id, inst.id, used, threshold)
                    summary["recovered"] += 1
            db.commit()
        return summary
    finally:
        db.close()


def check_manual_start(db: Session, tenant: models.Tenant, provider,
                       instance_id: str) -> tuple[bool, str]:
    """手动开机守卫：返回 (是否允许, 拒绝原因）。

    先拉一次实时流量再判（与参考实现一致）；实时读不到就改用采样兜底值；
    两边都读不到时放行——绝不拿未知数据拦人。
    """
    pool = cdt_pool_of(tenant.region or "")
    quota = CDT_POOL_QUOTAS[pool]
    row = (
        db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant.id,
                models.CdtProtection.instance_id == instance_id)
        .first()
    )
    threshold = effective_threshold(row, quota)
    used: float | None = None
    try:
        live = provider.get_cdt_traffic()
        if live.get("available") and live.get("used_gb") is not None:
            used = float(live["used_gb"])
    except Exception:  # noqa: BLE001 实时读取失败就改用采样值，不拦开机
        log.warning("手动开机守卫：实时流量读取失败，改用采样值 tenant_id=%s",
                    tenant.id, exc_info=True)
    if used is None:
        used = resolve_cdt_traffic(db, tenant.id, pool)["used_gb"]
    if used >= threshold:
        return False, (
            f"该实例当月 CDT 流量已用 {used:.2f} GB，达到阈值 {threshold:.2f} GB"
            f"（配额 {quota:.0f} GB），流量保护已禁止开机；请调高阈值或等下月流量重置后再开机"
        )
    return True, ""


def protection_status(db: Session, tenant: models.Tenant, region_id: str | None = None) -> dict:
    """保护状态总览（给 GET 接口用）：解析流量 + 实例列表 + 各行保护配置。"""
    provider = get_provider(tenant)
    pool = cdt_pool_of(region_id or tenant.region or "")
    quota = CDT_POOL_QUOTAS[pool]
    resolved = resolve_cdt_traffic(db, tenant.id, pool)
    instances = provider.list_instances(region_id=region_id)
    rows = {
        r.instance_id: r
        for r in db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant.id).all()
    }

    def _iso(v):
        return v.isoformat() if v is not None else None

    out = []
    for inst in instances:
        row = rows.get(inst.id)
        out.append({
            "instance_id": inst.id,
            "instance_name": inst.name,
            "status": inst.status.value,
            "threshold_gb": effective_threshold(row, quota),
            "threshold_is_default": row is None or row.threshold_gb is None,
            "enabled": True if row is None else bool(row.enabled),
            "over_limit": False if row is None else bool(row.over_limit),
            "over_limit_at": _iso(row.over_limit_at) if row else None,
            "last_checked_at": _iso(row.last_checked_at) if row else None,
            "last_used_gb": row.last_used_gb if row else None,
            "last_stop_mode": row.last_stop_mode if row else None,
            "last_error": row.last_error if row else None,
        })
    return {
        "tenant_id": tenant.id,
        "pool": pool,
        "pool_label": CDT_POOL_LABELS[pool],
        "used_gb": resolved["used_gb"],
        "used_source": resolved["source"],
        "used_note": resolved["note"],
        "quota_gb": quota,
        "sampled_at": _iso(resolved["sampled_at"]),
        "instances": out,
    }
