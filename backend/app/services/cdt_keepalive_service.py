"""CDT 单机保活服务：停机即拉起，可限运行窗口，超限时让位给流量保护。

设计要点（对照参考实现 cdt-management 的 reconcile_keepalives / keepalive_window，
按 zy-panel 现有风格重写，只保留语义）：
- 每 60 秒一轮（worker 节拍）：看到 Stopped 就下发一次开机，不做退避；
  Starting/Pending 等中间态不重复下发。
- 超限让位优先级最高：CdtProtection.over_limit 置位时绝不拉起；开机前还走一次
  手动开机守卫同款判定（check_manual_start），超限同样不拉。
- 运行窗口：时段与日期取交集，都空 = 不限。窗口外主动按停机偏好停机，
  只记审计、不发通知；回到窗口内同一轮恢复开机，同样安静。
  配置读不懂按“不限”处理（fail open，宁可多跑，不把机器钉死）。
- 恢复通知只发一次：worker 自己下发过开机、之后看到 Running，才补发一条
  “抢占恢复”通知（pending_recovery 位）；手动开机、窗口恢复开机都不发。
- 事件确认子系统先做简化版：没有 5 秒确认轮询，靠每轮的状态比对收尾；
  下发开机后等下一轮看到 Running 再通知，一台起不来时只在首试写审计，
  之后每轮只累加 start_attempts，不刷屏。
"""
import calendar
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..db import models
from ..db.session import SessionLocal
from ..providers import get_provider
from ..providers.base import PowerAction, ProviderError, ProviderStatus
from . import cdt_dns_service
from . import cdt_protection_service
from .notification_service import send_to_all

log = logging.getLogger(__name__)

# 全部轮换/窗口时刻都按上海时区算（跟调度器时区一致）
_SHANGHAI = ZoneInfo("Asia/Shanghai")

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# 巡检中看到的中间态：正在启动/停止，等它自己到位，不重复下发指令
_INTERMEDIATE = {ProviderStatus.STARTING, ProviderStatus.PENDING, ProviderStatus.STOPPING}
_STOPPED_STATES = {ProviderStatus.STOPPED, ProviderStatus.TERMINATED}


def parse_hhmm(value: str | None) -> int | None:
    """'06:00' -> 360（自当天 0 点起的分钟数）。非法/空返回 None。"""
    if not value:
        return None
    m = _HHMM_RE.match(str(value).strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def keepalive_window(row: models.Keepalive, now: datetime) -> tuple[bool, str]:
    """运行窗口判定：(此刻能不能跑, 人话摘要)。

    时段与日期取交集，都空 = 不限。
    时段：end > start 当天内；end < start 跨天到次日（如 20:00–06:00）；
    end == 00:00 且 start 非零表示到 24:00；end == start 等于全天。
    日期：同一月内 1 <= start <= end <= 31，超当月天数按月末截断。
    读不懂的配置（半截/格式错）按“不限”处理。
    """
    start = parse_hhmm(row.start_time)
    end = parse_hhmm(row.end_time)
    timed = start is not None and end is not None and start != end
    try:
        day_start = int(row.start_day) if row.start_day is not None else 0
        day_end = int(row.end_day) if row.end_day is not None else 0
    except (TypeError, ValueError):
        day_start = day_end = 0
    dated = 1 <= day_start <= day_end <= 31

    parts: list[str] = []
    if timed:
        assert start is not None and end is not None  # timed 为真时两者必有值
        if end > start:
            end_label = str(row.end_time)
        elif end == 0:
            end_label = "24:00"
        else:
            end_label = f"次日 {row.end_time}"
        parts.append(f"每天 {row.start_time}–{end_label}")
    if dated:
        parts.append(f"{day_start}–{day_end} 日")
    summary = " · ".join(parts)

    if timed:
        assert start is not None and end is not None
        minute = now.hour * 60 + now.minute
        if end > start:
            if not (start <= minute < end):
                return False, summary
        else:  # end < start：今天 start 之后，或次日 end 之前
            if not (minute >= start or minute < end):
                return False, summary
    if dated:
        month_days = calendar.monthrange(now.year, now.month)[1]
        if not (min(day_start, month_days) <= now.day <= min(day_end, month_days)):
            return False, summary
    return True, summary


def instance_in_group(db: Session, tenant_id: int, instance_id: str) -> bool:
    """互斥校验钩子：实例是否已被换班组/均衡组接管。

    查启用中的换班组成员（ShiftMember）与均衡组成员（BalanceMember）：同一
    租户下该实例只要在任意启用组的启用成员里，就算被接管。创建保活与每轮
    巡检都走这个钩子。
    """
    row = (
        db.query(models.ShiftMember)
        .join(models.ShiftGroup, models.ShiftMember.group_id == models.ShiftGroup.id)
        .filter(models.ShiftGroup.tenant_id == tenant_id,
                models.ShiftGroup.enabled.is_(True),
                models.ShiftMember.instance_id == instance_id,
                models.ShiftMember.enabled.is_(True))
        .first()
    )
    if row is not None:
        return True
    # 均衡组（Batch 6）：成员的 tenant_id 就是实例所属账号，按它匹配。
    row = (
        db.query(models.BalanceMember)
        .join(models.BalanceGroup, models.BalanceMember.group_id == models.BalanceGroup.id)
        .filter(models.BalanceMember.tenant_id == tenant_id,
                models.BalanceGroup.enabled.is_(True),
                models.BalanceMember.instance_id == instance_id,
                models.BalanceMember.enabled.is_(True))
        .first()
    )
    return row is not None


def validate_window(start_time: str | None, end_time: str | None,
                    start_day: int | None, end_day: int | None) -> str | None:
    """校验窗口配置，返回错误文案（合法返回 None）。

    时段两端要么都填合法 HH:MM，要么都不填；日期两端要么都填 1-31 且起 <= 止，
    要么都不填。
    """
    time_given = [v for v in (start_time, end_time) if v not in (None, "")]
    if time_given:
        if len(time_given) != 2:
            return "运行窗口的开始、结束时间须同时填写"
        if parse_hhmm(start_time) is None or parse_hhmm(end_time) is None:
            return "运行窗口时间格式须为 HH:MM（00:00–23:59）"
    day_given = [v for v in (start_day, end_day) if v is not None]
    if day_given:
        if len(day_given) != 2:
            return "运行窗口的开始、结束日期须同时填写"
        assert start_day is not None and end_day is not None
        if not (1 <= start_day <= end_day <= 31):
            return "运行窗口日期须为 1–31 号，且开始日期不大于结束日期"
    return None


def _notify_recovered(tenant: models.Tenant, instance_name: str, instance_id: str) -> None:
    """抢占恢复通知：保活拉起成功后补发一次。失败只记日志，不影响保活流程。"""
    title = "CDT 保活恢复"
    body = (
        f"租户：{tenant.name}\n"
        f"实例：{instance_name}（{instance_id}）\n"
        "处理：保活已将其重新拉起，现已恢复运行"
    )
    try:
        send_to_all(title, body, event="recovery")
    except Exception:  # noqa: BLE001 通知失败不影响保活流程
        log.warning("CDT 保活恢复通知发送异常 tenant_id=%s", tenant.id, exc_info=True)


def _row_dict(row: models.Keepalive, instance_status: str | None, in_window: bool,
              window_text: str, deferred: bool) -> dict:
    """页面展示用的一行（含实时状态）。"""
    def _iso(v):
        return v.isoformat() if v is not None else None

    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "instance_id": row.instance_id,
        "instance_name": row.instance_name,
        "region_id": row.region_id,
        "enabled": bool(row.enabled),
        "start_time": row.start_time,
        "end_time": row.end_time,
        "start_day": row.start_day,
        "end_day": row.end_day,
        "window_text": window_text,
        "in_window": in_window,
        "instance_status": instance_status,
        "window_paused": bool(row.window_paused),
        "deferred_over_limit": deferred,
        "pending_recovery": bool(row.pending_recovery),
        "start_attempts": row.start_attempts,
        "last_status": row.last_status,
        "last_action": row.last_action,
        "last_action_at": _iso(row.last_action_at),
        "last_error": row.last_error,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _list_instances_by_regions(provider, regions) -> dict:
    """按行涉及的地域分别拉实例列表后合并（行可能在非默认地域）。

    regions 含 None 时走租户默认地域；个别地域拉取失败只记日志、用其余地域
    的结果继续；全部地域都失败时抛 ProviderError（调用方按整轮跳过处理）。
    """
    out: dict = {}
    errors: list[str] = []
    for region in dict.fromkeys(regions):
        try:
            for inst in provider.list_instances(region_id=region):
                out.setdefault(inst.id, inst)
        except ProviderError as exc:
            errors.append(str(exc.message))
            log.warning("CDT 保活：实例列表查询失败 region=%s: %s", region, exc.message)
    if not out and errors:
        raise ProviderError(3104, f"实例列表查询失败：{errors[0]}", 502)
    return out


def keepalive_status(db: Session, tenant: models.Tenant) -> list[dict]:
    """保活状态总览（给 GET 接口用）：每行配实时实例状态 + 窗口判定。

    实例已释放/查不到时 status 为 None，行照常返回（配置本身还在）。
    """
    provider = get_provider(tenant)
    now = datetime.now(_SHANGHAI)
    rows = (
        db.query(models.Keepalive)
        .filter(models.Keepalive.tenant_id == tenant.id)
        .order_by(models.Keepalive.id.asc())
        .all()
    )
    protections = {
        r.instance_id: r
        for r in db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant.id).all()
    }
    try:
        instances = _list_instances_by_regions(
            provider, [None, *[r.region_id for r in rows if r.region_id]])
    except ProviderError:
        instances = {}
    out = []
    for row in rows:
        inst = instances.get(row.instance_id)
        in_window, window_text = keepalive_window(row, now)
        prot = protections.get(row.instance_id)
        deferred = bool(prot and prot.over_limit)
        out.append(_row_dict(
            row,
            inst.status.value if inst is not None else None,
            in_window, window_text, deferred,
        ))
    return out


def _run_one(db: Session, tenant: models.Tenant, provider, row: models.Keepalive,
             inst, now: datetime, now_shanghai: datetime) -> str:
    """单台一轮保活。返回动作：running / started / starting / stopped_window /
    paused_window / deferred_over_limit / skipped / failed。调用方负责 commit。"""
    in_window, window_text = keepalive_window(row, now_shanghai)
    status = inst.status
    row.instance_name = inst.name
    row.last_status = status.value
    row.last_error = None

    # --- 超限让位（最高优先级）：保护标记置位时绝不拉起，标记清除后自动恢复。
    prot = (
        db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant.id,
                models.CdtProtection.instance_id == row.instance_id)
        .first()
    )
    if prot is not None and prot.over_limit:
        row.last_action = "deferred_over_limit"
        row.last_action_at = now
        return "deferred_over_limit"

    # --- 运行窗口外：主动停机（只记审计，不发通知），已停的只标记暂停。
    if not in_window:
        if status not in _STOPPED_STATES and status not in _INTERMEDIATE:
            try:
                mode = provider.stop_instance_with_fallback(row.instance_id, region_id=row.region_id)
            except ProviderError as exc:
                row.last_error = f"窗口外停机失败：{exc.message}"[:300]
                log.warning("CDT 保活窗口外停机失败 tenant_id=%s instance=%s: %s",
                            tenant.id, row.instance_id, exc.message)
                return "failed"
            mode_label = "节省停机（停机不收费）" if mode == "StopCharging" else "普通停机"
            write_log(db, None, "aliyun.cdt_keepalive_paused",
                      f"CDT 单机保活：{inst.name}（{row.instance_id}）不在运行窗口"
                      f"{f'（{window_text}）' if window_text else ''}，已按{mode_label}停机（不发通知）")
            log.info("CDT 保活窗口暂停 tenant_id=%s instance=%s mode=%s",
                     tenant.id, row.instance_id, mode)
        if not row.window_paused:
            row.window_paused = True
            row.last_action = "paused_window"
            row.last_action_at = now
        # 进入窗口暂停，之前未确认的恢复通知位作废：窗口恢复那次开机是安静的，
        # 不能让上一轮的 pending 在恢复后误发一条“抢占恢复”通知。
        row.pending_recovery = False
        return "paused_window"

    # --- 回到窗口内：清暂停标记，同一轮恢复开机（安静，不发恢复通知）。
    resumed = False
    if row.window_paused:
        row.window_paused = False
        resumed = True
        write_log(db, None, "aliyun.cdt_keepalive_resumed",
                  f"CDT 单机保活：{inst.name}（{row.instance_id}）回到运行窗口"
                  f"{f'（{window_text}）' if window_text else ''}，恢复保活（不发通知）")
        log.info("CDT 保活窗口恢复 tenant_id=%s instance=%s", tenant.id, row.instance_id)

    # --- 运行中：若之前保活拉起过，等的就是这一刻，补发一次恢复通知。
    if status == ProviderStatus.RUNNING:
        if row.pending_recovery:
            row.pending_recovery = False
            row.start_attempts = 0
            _notify_recovered(tenant, inst.name, row.instance_id)
            write_log(db, None, "aliyun.cdt_keepalive_recovered",
                      f"CDT 单机保活：{inst.name}（{row.instance_id}）已恢复运行（保活拉起成功）")
            row.last_action = "recovered"
            row.last_action_at = now
            return "recovered"
        row.last_action = "running"
        row.last_action_at = now
        return "running"

    # --- 中间态：等它自己到位，不重复下发。
    if status in _INTERMEDIATE:
        row.last_action = "starting"
        row.last_action_at = now
        return "starting"

    # --- 已停止：开机前先过超限守卫（与手动开机同款判定），超限不拉。
    if status in _STOPPED_STATES:
        allowed, reason = cdt_protection_service.check_manual_start(
            db, tenant, provider, row.instance_id)
        if not allowed:
            row.last_action = "deferred_over_limit"
            row.last_action_at = now
            row.last_error = reason[:300]
            return "deferred_over_limit"
        try:
            provider.power_instance(row.instance_id, PowerAction.START, region_id=row.region_id)
        except ProviderError as exc:
            row.last_error = f"开机失败：{exc.message}"[:300]
            log.warning("CDT 保活拉起失败 tenant_id=%s instance=%s: %s",
                        tenant.id, row.instance_id, exc.message)
            return "failed"
        # 保活拉起后强制核查 DDNS：读一次 Cloudflare 真实值，一致跳过 PUT。
        # Best-effort：核查失败只记日志，不影响保活流程。实例刚下发开机、
        # 公网 IP 尚未分配时核查会跳过（目标未运行），由 60 秒对账兜底。
        try:
            cdt_dns_service.force_verify_dns_for_instance(tenant.id, row.instance_id)
        except Exception:  # noqa: BLE001
            log.warning("CDT 保活拉起后 DDNS 核查异常 tenant_id=%s instance=%s",
                        tenant.id, row.instance_id, exc_info=True)
        row.start_attempts += 1
        # 首试写审计，之后只累加不刷屏；窗口恢复那次开机同样安静。
        if row.start_attempts == 1 and not resumed:
            write_log(db, None, "aliyun.cdt_keepalive_started",
                      f"CDT 单机保活：{inst.name}（{row.instance_id}）已停机，下发开机指令")
        if not resumed:
            row.pending_recovery = True
        row.last_action = "started"
        row.last_action_at = now
        return "started"

    # 其他未知状态：不动，只记录。
    row.last_action = "skipped"
    row.last_action_at = now
    return "skipped"


def run_keepalive_for_tenant(tenant_id: int) -> dict:
    """单租户一轮保活检查（同步函数，worker 经 to_thread 调用）。

    流程：拉实例列表 → 逐条保活配置走 _run_one（超限让位 → 窗口 → 拉起/恢复）。
    组冲突（换班组/均衡组）尚未落地，instance_in_group 恒为 False，钩子已留好。
    返回本轮小结。
    """
    db = SessionLocal()
    try:
        tenant = db.get(models.Tenant, tenant_id)
        if tenant is None:
            return {"tenant_id": tenant_id, "skipped": "tenant not found"}
        try:
            provider = get_provider(tenant)
        except ProviderError as exc:
            log.warning("CDT 保活：租户 provider 初始化失败 tenant_id=%s: %s", tenant_id, exc.message)
            return {"tenant_id": tenant_id, "skipped": exc.message}
        rows = (
            db.query(models.Keepalive)
            .filter(models.Keepalive.tenant_id == tenant_id)
            .order_by(models.Keepalive.id.asc())
            .all()
        )
        if not rows:
            return {"tenant_id": tenant_id, "checked": 0}
        try:
            instances = _list_instances_by_regions(
                provider, [None, *[r.region_id for r in rows if r.region_id]])
        except ProviderError as exc:
            log.warning("CDT 保活：实例列表查询失败 tenant_id=%s: %s", tenant_id, exc.message)
            return {"tenant_id": tenant_id, "skipped": exc.message}
        now = datetime.now()
        now_shanghai = datetime.now(_SHANGHAI)
        summary: dict = {"tenant_id": tenant_id, "checked": 0, "started": 0,
                         "running": 0, "recovered": 0, "paused_window": 0,
                         "deferred_over_limit": 0, "failed": 0}
        for row in rows:
            if not row.enabled:
                continue
            if instance_in_group(db, tenant_id, row.instance_id):
                continue
            inst = instances.get(row.instance_id)
            if inst is None:
                row.last_error = "实例不存在或已释放"
                row.last_action = "skipped"
                row.last_action_at = now
                db.commit()
                continue
            summary["checked"] += 1
            try:
                result = _run_one(db, tenant, provider, row, inst, now, now_shanghai)
            except Exception:  # noqa: BLE001 单台异常不掀翻整轮
                log.exception("CDT 保活单台异常 tenant_id=%s instance=%s", tenant_id, row.instance_id)
                row.last_error = "保活检查异常"
                result = "failed"
            if result in summary:
                summary[result] += 1
            db.commit()
        return summary
    finally:
        db.close()
