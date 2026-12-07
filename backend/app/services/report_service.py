"""每日健康报告：聚合真实数据生成中文日报，通过通知渠道定时发送。

数据来源（全部真实，无 mock）：
- 实例总览：inspection_service.inspect_all() 的实时巡检结果（按租户分组的总数/运行中/已停止）
- 抢机任务：snatch_tasks 表按状态计数
- 换 IP：ip_tasks 表今日创建的任务按状态计数
- 巡检告警：inspect_all() 本次运行发现的 issues
- CDT 段：只读 DB（cdt_traffic_samples 最新样本 / keepalives / shift_* /
  balance_* / cdt_protection），不打实时云 API；无 CDT 数据时整段省略
数据不足的章节直接省略，不编造。
"""
import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..db import models
from ..db.session import SessionLocal
from . import inspection_service, notification_service

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Shanghai")
WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"]

KEY_ENABLED = "daily_report_enabled"
KEY_TIME = "daily_report_time"
KEY_LAST_SENT = "daily_report_last_sent"
DEFAULT_TIME = "08:00"


def _get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(models.SystemSetting, key)
    return (row.value if row and row.value else default).strip()


def _set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(models.SystemSetting, key)
    if row is None:
        db.add(models.SystemSetting(key=key, value=value, is_secret=False))
    else:
        row.value = value
    db.commit()


def validate_time(value: str) -> str:
    """校验 HH:MM（24 小时制），非法时抛 ValueError。"""
    v = (value or "").strip()
    try:
        hh, mm = v.split(":")
        h, m = int(hh), int(mm)
    except (ValueError, AttributeError):
        raise ValueError(f"时间格式非法，应为 HH:MM（如 08:00），当前：{value!r}")
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"时间超出范围，应为 00:00~23:59，当前：{value!r}")
    return f"{h:02d}:{m:02d}"


def get_report_config(db: Session) -> dict:
    try:
        time_str = validate_time(_get_setting(db, KEY_TIME, DEFAULT_TIME))
    except ValueError:
        time_str = DEFAULT_TIME
    return {
        "enabled": _get_setting(db, KEY_ENABLED, "0") == "1",
        "time": time_str,
        "last_sent": _get_setting(db, KEY_LAST_SENT, ""),
    }


def set_report_config(db: Session, enabled: bool, time: str) -> dict:
    time_str = validate_time(time)
    _set_setting(db, KEY_ENABLED, "1" if enabled else "0")
    _set_setting(db, KEY_TIME, time_str)
    return get_report_config(db)


def _status_counts(db: Session, model, date_col=None) -> dict[str, int]:
    q = db.query(model.status, func.count(model.id))
    if date_col is not None:
        q = q.filter(func.date(date_col) == date.today().isoformat())
    return dict(q.group_by(model.status).all())


POOL_LABELS = {"china": "中国内地", "international": "非中国内地（含香港）"}


def _latest_sample(db: Session, tenant_id: int, pool: str):
    return (
        db.query(models.CdtTrafficSample)
        .filter(models.CdtTrafficSample.tenant_id == tenant_id,
                models.CdtTrafficSample.pool == pool)
        .order_by(models.CdtTrafficSample.sampled_at.desc(), models.CdtTrafficSample.id.desc())
        .first()
    )


def _cdt_report_lines(db: Session, tenants: list) -> list[str]:
    """CDT 段（只读 DB）。无 CDT 数据（无流量样本且无保活/换班/均衡/保护配置）
    时返回空列表，整段省略、不留空标题。"""
    keepalives = db.query(models.Keepalive).all()
    shift_groups = db.query(models.ShiftGroup).order_by(models.ShiftGroup.id).all()
    balance_groups = db.query(models.BalanceGroup).order_by(models.BalanceGroup.id).all()
    protections = db.query(models.CdtProtection).all()
    aliyun_tenants = [t for t in tenants if t.provider == "aliyun"]
    # 每阿里云租户两池最新样本
    samples: dict[tuple[int, str], object] = {}
    for tenant in aliyun_tenants:
        for pool in POOL_LABELS:
            sample = _latest_sample(db, tenant.id, pool)
            if sample is not None:
                samples[(tenant.id, pool)] = sample
    if not samples and not keepalives and not shift_groups and not balance_groups and not protections:
        return []

    tenant_names = {t.id: t.name for t in tenants}
    lines = ["📶 CDT 流量与调度"]
    for tenant in aliyun_tenants:
        parts = []
        for pool, label in POOL_LABELS.items():
            sample = samples.get((tenant.id, pool))
            if sample is None:
                parts.append(f"{label}暂无采样")
            elif sample.used_gb is None:
                parts.append(f"{label}读数不可用（配额 {sample.quota_gb:.0f} GB）")
            else:
                parts.append(f"{label} {sample.used_gb:.2f}/{sample.quota_gb:.0f} GB")
        if parts:
            lines.append(f"▪ {tenant.name}：" + " · ".join(parts))

    enabled_keep = [k for k in keepalives if k.enabled]
    paused = sum(1 for k in keepalives if k.window_paused)
    lines.append(f"▪ 保活：共 {len(keepalives)} 台（启用 {len(enabled_keep)} 台，窗口暂停 {paused} 台）")

    if shift_groups:
        from . import cdt_shift_service

        for group in shift_groups:
            head = f"▪ 换班组「{group.name}」（{tenant_names.get(group.tenant_id, '未知租户')}）"
            if not group.enabled:
                lines.append(f"{head}：已停用")
            elif group.breaker:
                reason = f"（{group.breaker_reason}）" if group.breaker_reason else ""
                lines.append(f"{head}：熔断中{reason}")
            else:
                members = cdt_shift_service.active_members(db, group.id)
                picked = cdt_shift_service.actual_duty(db, group, members, datetime.now(TZ)) if members else None
                if picked is None:
                    lines.append(f"{head}：无启用成员，当班未知")
                else:
                    duty = picked[0]
                    lines.append(f"{head}：当班 {duty.instance_name or duty.instance_id}")

    if balance_groups:
        from ..providers.aliyun import cdt_pool_of

        for group in balance_groups:
            head = f"▪ 均衡组「{group.name}」（{tenant_names.get(group.tenant_id, '未知租户')}）"
            if not group.enabled:
                lines.append(f"{head}：已停用")
                continue
            members = (
                db.query(models.BalanceMember)
                .filter(models.BalanceMember.group_id == group.id)
                .all()
            )
            running = next((m for m in members if m.instance_id == group.running_instance_id), None) \
                if group.running_instance_id else None
            if running is None:
                duty_text = "暂无在跑成员记录"
            else:
                duty_text = f"当班 {running.instance_name or running.instance_id}"
                member_tenant = next((t for t in tenants if t.id == running.tenant_id), None)
                pool = cdt_pool_of(running.region_id or (member_tenant.region if member_tenant else None))
                sample = samples.get((running.tenant_id, pool)) or _latest_sample(db, running.tenant_id, pool)
                if sample is not None and sample.used_gb is not None:
                    duty_text += f"（{POOL_LABELS.get(pool, pool)}已用 {sample.used_gb:.2f}/{sample.quota_gb:.0f} GB）"
                else:
                    duty_text += "（用量读数不可用）"
            if group.exhausted:
                reason = f"（{group.exhausted_reason}）" if group.exhausted_reason else ""
                duty_text += f"，已耗尽{reason}"
            lines.append(f"{head}：{duty_text}")

    over = [r for r in protections if r.over_limit]
    if over:
        lines.append("▪ 超限标记：")
        for row in over:
            used = f"，上次判定已用 {row.last_used_gb:.2f} GB" if row.last_used_gb is not None else ""
            lines.append(
                f"  ⚠️ {tenant_names.get(row.tenant_id, '未知租户')}/"
                f"{row.instance_name or row.instance_id}{used}")
    else:
        lines.append("▪ 超限标记：无")
    lines.append("")
    return lines


def build_daily_report(db: Session) -> str:
    """生成日报正文。章节无数据时省略。"""
    now = datetime.now(TZ)
    lines = [f"📊 OCI 面板每日健康报告", f"{now.strftime('%Y-%m-%d')}（周{WEEKDAYS[now.weekday()]}）", ""]

    # 1. 实例总览 + 巡检（实时查询，单租户失败隔离）
    tenants = db.query(models.Tenant).order_by(models.Tenant.id).all()
    if not tenants:
        lines += ["暂无租户配置，请先添加租户后再查看日报。"]
        return "\n".join(lines).strip()

    try:
        inspection = inspection_service.inspect_all(db)
    except Exception as exc:
        log.exception("日报巡检聚合失败")
        inspection = {"per_tenant": [], "issues": [], "errors": [{"message": str(exc)[:200]}]}

    lines.append("🖥️ 实例总览")
    total = running = stopped = 0
    for pt in inspection.get("per_tenant", []):
        t_total = pt.get("total", 0) or 0
        t_running = pt.get("running", 0) or 0
        t_stopped = pt.get("stopped", 0) or 0
        total += t_total
        running += t_running
        stopped += t_stopped
        lines.append(f"▪ {pt.get('tenant', '未知租户')}：共 {t_total} 台（运行中 {t_running} / 已停止 {t_stopped}）")
    for e in inspection.get("errors", []):
        lines.append(f"▪ {e.get('tenant', '未知租户')}：查询失败（{(e.get('message') or '')[:60]}）")
    lines.append(f"合计：{total} 台（运行中 {running} / 已停止 {stopped}）")
    lines.append("")

    # 2. 抢机任务状态
    snatch = _status_counts(db, models.SnatchTask)
    if snatch:
        parts = []
        if snatch.get("running"):
            parts.append(f"进行中 {snatch['running']}")
        if snatch.get("success"):
            parts.append(f"已成功 {snatch['success']}")
        if snatch.get("failed"):
            parts.append(f"已失败 {snatch['failed']}")
        if snatch.get("paused"):
            parts.append(f"已暂停 {snatch['paused']}")
        if snatch.get("pending"):
            parts.append(f"待开始 {snatch['pending']}")
        if parts:
            lines.append("🎯 抢机任务")
            lines.append(" · ".join(parts))
            lines.append("")

    # 3. 今日换 IP
    ip_counts = _status_counts(db, models.IpTask, models.IpTask.created_at)
    if ip_counts:
        parts = []
        if ip_counts.get("success"):
            parts.append(f"成功 {ip_counts['success']} 次")
        if ip_counts.get("failed"):
            parts.append(f"失败 {ip_counts['failed']} 次")
        active = (ip_counts.get("pending") or 0) + (ip_counts.get("running") or 0)
        if active:
            parts.append(f"进行中 {active} 次")
        lines.append("🔄 换 IP（今日）")
        lines.append(" · ".join(parts) if parts else "今日暂无换 IP 任务")
        lines.append("")

    # 4. CDT 段（只读 DB；无 CDT 数据时整段省略）
    try:
        lines += _cdt_report_lines(db, tenants)
    except Exception:
        log.exception("日报 CDT 段生成失败，本次省略")

    # 5. 巡检告警
    issues = inspection.get("issues", []) or []
    if issues:
        lines.append("🩺 巡检告警")
        for issue in issues[:20]:
            tenant = issue.get("tenant", "")
            inst = issue.get("instance", "")
            msg = (issue.get("message") or "")[:80]
            where = f"{tenant}/{inst}" if inst else tenant
            lines.append(f"⚠️ [{where}] {msg}")
        if len(issues) > 20:
            lines.append(f"…另有 {len(issues) - 20} 条告警，详见巡检页面")
        lines.append("")

    return "\n".join(lines).strip()


def send_daily_report(db: Session, user_id: int | None = None, mark_sent: bool = True) -> dict:
    """生成并通过所有已启用通知渠道发送日报。mark_sent=False 时不更新 last_sent（测试发送用）。"""
    tenants = db.query(models.Tenant).count()
    body = build_daily_report(db)
    title = "OCI 面板每日健康报告"
    if tenants == 0:
        log.info("日报：无租户配置，跳过自动发送")
        return {"dispatched": False, "reason": "no_tenants", "body": body}
    result = notification_service.send_to_all(title, body)
    total_channels = len(result.get("results", []))
    if mark_sent and (total_channels == 0 or result.get("sent", 0) > 0):
        # 无渠道可发，或至少一个渠道成功 → 视为今日已发送；全失败则不标记，5 分钟后重试
        _set_setting(db, KEY_LAST_SENT, datetime.now(TZ).date().isoformat())
    if user_id is not None:
        write_log(db, user_id, "report.send",
                  f"发送每日健康报告（渠道成功 {result.get('sent', 0)} / 失败 {result.get('failed', 0)}）")
    return {
        "dispatched": True,
        "body": body,
        "channels_ok": result.get("sent", 0),
        "channels_failed": result.get("failed", 0),
        "results": result.get("results", []),
    }


async def check_and_send_daily_report() -> None:
    """APScheduler 定时入口：每天到点发送一次。配置落库，docker 重启后自动恢复。"""
    db = SessionLocal()
    try:
        cfg = get_report_config(db)
        if not cfg["enabled"]:
            return
        now = datetime.now(TZ)
        today = now.date().isoformat()
        if cfg["last_sent"] == today:
            return
        hh, mm = (int(x) for x in cfg["time"].split(":"))
        if now.hour * 60 + now.minute < hh * 60 + mm:
            return
        if db.query(models.Tenant).count() == 0:
            return  # 无租户时静默跳过，不刷日志
        log.info("每日健康报告到点发送（配置时间 %s）", cfg["time"])
        result = send_daily_report(db)
        log.info("每日健康报告发送结果：%s", {k: v for k, v in result.items() if k != "body"})
    except Exception:
        log.exception("每日健康报告定时发送失败")
    finally:
        db.close()
