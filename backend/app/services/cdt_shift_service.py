"""CDT 联合换班服务：排班算法 + 换班引擎（先开当班、确认 Running 再停旧当班）
+ 故障转移 + 熔断 + 手动换班。

设计要点（对照参考实现 cdt-management 的 shift.py，按 zy-panel 现有风格重写，
只保留语义）：
- 排班三模式：hours（一天一轮按工时累加，anchor_at 为轮换原点）、timetable
  （一天一轮按固定时刻表，成员 start_time 划分全天）、monthly（一月一轮按天数，
  从当月 1 号依次铺开，最后一位排到月末）。anchor_at 是排班唯一的持久化状态；
  手动换班在 hours 模式下 = 平移 anchor_at，timetable/monthly 模式下 anchor
  不起作用，改写当前班次的 run 覆盖（manual）。全部时刻按上海时区算
  （与计费月口径一致）。
- 时钟只是默认答案：本班次发生过故障转移（run.failover）或手动换班
  （run.manual）时，实际当班以 run.duty_instance_id 为准——谁问“现在谁当班”
  都必须走 actual_duty。
- 换班顺序不能反：先开新当班、等它 Running 再停旧当班（其他在跑的组员），
  最后同步 DDNS。事件确认用简化版：没有 5 秒确认轮询，靠每轮状态比对收尾，
  加速轮每 10 秒只在有进行中换班时跑。
- 判死双条件：开机指令连续失败 3 次且首试至今满 180 秒，才算起不来；
  STARTING 状态有 480 秒宽限，超宽限仍未 Running 直接判死。被判死的成员
  本班次不再尝试（记 dead_instances），下一台顶上并保持粘性。
- 超限成员视同不可用：当班成员超限时故障转移（reason=traffic），不计开机尝试。
- 熔断：组内无可用成员时置位并通知一次，人工重置前不再尝试换班。
- 一月一轮的代班每天 0 点复位：转移原因是 stall 且非手动时，隔天重新请排班表
  上的当班上线；traffic 原因不清（原当班已烧到阈值，整段都不该再让它跑）。
- 一台实例最多只属于一个流程（保活 / 一个换班组 / 一个均衡组），互斥校验见
  cdt_keepalive_service.instance_in_group 与建成员时的校验。
"""
import calendar
import json
import logging
import re
from datetime import datetime, timedelta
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

# 全部轮换时刻都按上海时区算（跟调度器时区、计费月口径一致）
_SHANGHAI = ZoneInfo("Asia/Shanghai")

# 判死双条件：开机指令失败次数 + 首试至今的墙钟秒数
DEAD_ATTEMPTS = 3
DEAD_WINDOW_SEC = 180
# STARTING 宽限：下发开机后实例一直处在 STARTING，超过这么久仍未 Running 直接判死
STARTING_GRACE_SEC = 480
# 换班期间巡检让位时长（秒）：进行中换班的组，对账 15 分钟内不动其记录
SHIFT_DNS_HOLD_SEC = 900

ROTATION_MODES = ("hours", "timetable", "monthly")
ROTATION_MODE_LABELS = {"hours": "按工时轮换", "timetable": "固定时刻表", "monthly": "按月轮换"}

# 班次运行状态：pending 待开始 / switching 换班中 / settled 已结算 /
# failover 发生过故障转移 / manual 发生过手动换班 / breaker 触发熔断 / error 异常
RUN_PHASES = ("pending", "switching", "settled", "failover", "manual", "breaker", "error")
# 进行中的班次：换班引擎与 DDNS 让位都以它为准
OPEN_RUN_PHASES = ("pending", "switching", "failover", "manual")

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_INTERMEDIATE = {ProviderStatus.STARTING, ProviderStatus.PENDING, ProviderStatus.STOPPING}


def parse_hhmm(value: str | None) -> int | None:
    """'06:00' -> 360（自当天 0 点起的分钟数）。非法/空返回 None。"""
    if not value:
        return None
    m = _HHMM_RE.match(str(value).strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _day_key(now_sh: datetime) -> str:
    """组时区下的自然日（YYYY-MM-DD）。"""
    return now_sh.strftime("%Y-%m-%d")


def _ts_today(now_sh: datetime, minutes: int) -> int:
    """今天 minutes 时刻的 unix 秒（上海时区）。"""
    base = now_sh.replace(hour=0, minute=0, second=0, microsecond=0)
    return int((base + timedelta(minutes=minutes)).timestamp())


def active_members(db: Session, group_id: int) -> list[models.ShiftMember]:
    """启用的成员，按 position 顺序。模式无关的凭据不合法（hours<=0 / days<=0 /
    start_time 非法）时不参与轮换——一天一轮看工时/时刻表，一月一轮看天数，
    混着判会让月模式的成员（hours 可能是 0）整组消失。"""
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return []
    rows = (
        db.query(models.ShiftMember)
        .filter(models.ShiftMember.group_id == group_id,
                models.ShiftMember.enabled.is_(True))
        .order_by(models.ShiftMember.position.asc(), models.ShiftMember.id.asc())
        .all()
    )
    if group.rotation_mode == "monthly":
        return [r for r in rows if (r.days or 0) > 0]
    if group.rotation_mode == "timetable":
        return [r for r in rows if parse_hhmm(r.start_time) is not None]
    return [r for r in rows if (r.hours or 0) > 0]


# ---------------- 排班算法（纯函数：group + members + 时刻 -> 当班/下一班）----------------

def _duty_at_hours(group: models.ShiftGroup, members: list[models.ShiftMember],
                   now_ts: int) -> tuple[models.ShiftMember, int]:
    total = sum(float(m.hours) for m in members) * 3600
    anchor = group.anchor_at if group.anchor_at else now_ts
    elapsed = max(0.0, now_ts - anchor)
    cycle_index = int(elapsed // total)
    offset = elapsed - cycle_index * total
    accumulated = 0.0
    for member in members:
        span = float(member.hours) * 3600
        if offset < accumulated + span:
            return member, int(anchor + cycle_index * total + accumulated)
        accumulated += span
    last = members[-1]
    return last, int(anchor + cycle_index * total + accumulated - float(last.hours) * 3600)


def _duty_at_timetable(members: list[models.ShiftMember],
                       now_sh: datetime) -> tuple[models.ShiftMember, int]:
    timed = sorted(((m, parse_hhmm(m.start_time)) for m in members), key=lambda x: x[1] or 0)
    minute = now_sh.hour * 60 + now_sh.minute
    n = len(timed)
    for i, (member, start) in enumerate(timed):
        assert start is not None
        if i < n - 1:
            nxt = timed[i + 1][1]
            assert nxt is not None
            if start <= minute < nxt:
                return member, _ts_today(now_sh, start)
        else:
            # 最后一班跨天：[start, 24:00) ∪ [0, 首班 start)
            first_start = timed[0][1]
            assert first_start is not None
            if minute >= start:
                return member, _ts_today(now_sh, start)
            if minute < first_start:
                return member, _ts_today(now_sh, start) - 86400
    first, first_start = timed[0]
    assert first_start is not None
    return first, _ts_today(now_sh, first_start)


def _month_layout(members: list[models.ShiftMember], year: int, month: int,
                  ) -> list[tuple[models.ShiftMember, int, int]]:
    """当月排班表：[(成员, 起始日, 结束日)]，日号从 1 开始、含首尾。

    前面的人各上自己填的天数，最后一位一直排到月末——28/29/30/31 天的月份
    因此能自动伸缩，不用每月改配置。前面的人把整月排完了，后面的人这段就是空的。
    """
    days_in_month = calendar.monthrange(year, month)[1]
    layout: list[tuple[models.ShiftMember, int, int]] = []
    cursor = 1
    for index, member in enumerate(members):
        remaining = days_in_month - cursor + 1
        if remaining <= 0:
            break
        span = remaining if index == len(members) - 1 else int(member.days or 0)
        span = min(max(span, 0), remaining)
        if span <= 0:
            continue
        layout.append((member, cursor, cursor + span - 1))
        cursor += span
    return layout


def _duty_at_month(members: list[models.ShiftMember],
                   now_sh: datetime) -> tuple[models.ShiftMember, int]:
    layout = _month_layout(members, now_sh.year, now_sh.month)
    month_start = now_sh.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for member, start_day, end_day in layout:
        if start_day <= now_sh.day <= end_day:
            return member, int((month_start + timedelta(days=start_day - 1)).timestamp())
    # 排班表没盖住今天（前面的人把整月排完、最后一位没位置）：第一位兜底，
    # 至少保证有一台在跑，不要出现“谁都不当班”。
    member, start_day, _ = layout[0]
    return member, int((month_start + timedelta(days=start_day - 1)).timestamp())


def duty_at(group: models.ShiftGroup, members: list[models.ShiftMember],
            now: datetime) -> tuple[models.ShiftMember, int] | None:
    """返回 (当班成员, 该班次开始时间戳）。按 position 顺序循环轮换。

    一台成员也算当班（它永远当班，只做保活式看护）；零成员返回 None。
    """
    if not members:
        return None
    now_ts = int(now.timestamp())
    if group.rotation_mode == "monthly":
        return _duty_at_month(members, now)
    if group.rotation_mode == "timetable":
        return _duty_at_timetable(members, now)
    return _duty_at_hours(group, members, now_ts)


def next_switch_at(group: models.ShiftGroup, members: list[models.ShiftMember],
                   now: datetime) -> int | None:
    """下一班开始时间戳（unix 秒）。零成员返回 None。"""
    if not members:
        return None
    now_ts = int(now.timestamp())
    if group.rotation_mode == "monthly":
        layout = _month_layout(members, now.year, now.month)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        for _member, start_day, end_day in layout:
            if start_day <= now.day <= end_day:
                return int((month_start + timedelta(days=end_day)).timestamp())
        return int((month_start + timedelta(
            days=calendar.monthrange(now.year, now.month)[1])).timestamp())
    if group.rotation_mode == "timetable":
        timed = sorted((parse_hhmm(m.start_time) for m in members if parse_hhmm(m.start_time) is not None))
        minute = now.hour * 60 + now.minute
        for start in timed:
            if start > minute:
                return _ts_today(now, start)
        return _ts_today(now, timed[0]) + 86400
    total = sum(float(m.hours) for m in members) * 3600
    anchor = group.anchor_at if group.anchor_at else now_ts
    elapsed = max(0.0, now_ts - anchor)
    cycle_index = int(elapsed // total)
    offset = elapsed - cycle_index * total
    accumulated = 0.0
    for member in members:
        accumulated += float(member.hours) * 3600
        if offset < accumulated:
            return int(anchor + cycle_index * total + accumulated)
    return int(anchor + (cycle_index + 1) * total)


def _get_run(db: Session, group_id: int, slot: int) -> models.ShiftRun | None:
    return (
        db.query(models.ShiftRun)
        .filter(models.ShiftRun.group_id == group_id, models.ShiftRun.slot == slot)
        .first()
    )


def actual_duty(db: Session, group: models.ShiftGroup, members: list[models.ShiftMember],
                now: datetime) -> tuple[models.ShiftMember, int, models.ShiftRun | None] | None:
    """此刻真正当班的是谁：返回 (当班成员, 班次开始时间戳, 班次记录）。

    时钟只是默认答案。本班次里如果发生过故障转移（run.failover）或者人工点过
    立即换班（run.manual），实际当班是 run.duty_instance_id 覆盖出来的那台。
    """
    picked = duty_at(group, members, now)
    if picked is None:
        return None
    member, slot = picked
    run = _get_run(db, group.id, slot)
    if run is not None and (run.failover or run.manual) and run.duty_instance_id:
        for candidate in members:
            if candidate.instance_id == run.duty_instance_id:
                return candidate, slot, run
        # 被指定的那台已经被移出组 / 停用了：按时钟算，别拿不存在的当班
    return member, slot, run


def current_duty_instance(db: Session, group: models.ShiftGroup) -> tuple[str | None, str]:
    """给 DDNS 用：此刻当班实例 ID。(instance_id, 拿不到的原因）。"""
    members = active_members(db, group.id)
    if not members:
        return None, "换班组无启用成员"
    picked = actual_duty(db, group, members, datetime.now(_SHANGHAI))
    if picked is None:
        return None, "换班组无当班成员"
    return picked[0].instance_id, ""

# ---------------- 校验 ----------------

def validate_group(rotation_mode: str) -> str | None:
    """校验组模式，返回错误文案（合法返回 None）。"""
    if rotation_mode not in ROTATION_MODES:
        return f"轮换模式须为 {' / '.join(ROTATION_MODES)}"
    return None


def validate_member_for_mode(rotation_mode: str, hours: float | None,
                             days: int | None, start_time: str | None) -> str | None:
    """按组模式校验成员的排班凭据，返回错误文案（合法返回 None）。"""
    if rotation_mode == "monthly":
        if days is None or not (1 <= days <= 31):
            return "一月一轮模式下，每位成员的天数须为 1–31"
    elif rotation_mode == "timetable":
        if parse_hhmm(start_time) is None:
            return "固定时刻表模式下，每位成员的上班时刻须为 HH:MM（00:00–23:59）"
    else:
        if hours is None or not (0 < hours <= 24 * 31):
            return "按工时轮换模式下，每位成员的工时须大于 0 小时"
    return None


# ---------------- 通知 ----------------

def _notify(db: Session, tenant: models.Tenant, title: str, body: str, event: str) -> None:
    try:
        send_to_all(title, body, event=event)
    except Exception:  # noqa: BLE001 通知失败不影响换班流程
        log.warning("CDT 换班通知发送异常 tenant_id=%s title=%s", tenant.id, title, exc_info=True)


def _notify_shift_done(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
                       old_name: str, new_name: str) -> None:
    _notify(db, tenant, "CDT 换班完成",
            f"租户：{tenant.name}\n换班组：{group.name}\n"
            f"当班已由 {old_name} 换为 {new_name}\n处理：新当班已确认运行，旧当班已停机，DNS 已同步",
            event="shift")


def _notify_failover(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
                     failed_name: str, new_name: str, reason: str) -> None:
    why = "当班实例流量超限" if reason == "traffic" else "当班实例连续开机失败"
    _notify(db, tenant, "CDT 换班故障转移",
            f"租户：{tenant.name}\n换班组：{group.name}\n"
            f"{why}：{failed_name} 已被判为不可用\n处理：已安排 {new_name} 接替当班（粘性代班，本班次内不再换回）",
            event="failover")


def _notify_breaker(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
                    reason: str) -> None:
    _notify(db, tenant, "CDT 换班熔断",
            f"租户：{tenant.name}\n换班组：{group.name}\n"
            f"熔断原因：{reason}\n处理：组内已无可用成员，换班已暂停，请人工检查后在面板重置熔断",
            event="breaker")


# ---------------- 手动换班 / 熔断重置 ----------------

def manual_shift(db: Session, group: models.ShiftGroup,
                 target_instance_id: str | None,
                 now: datetime | None = None) -> tuple[models.ShiftMember, str]:
    """手动换班：返回 (目标成员, 说明）。

    hours 模式：把 anchor_at 平移到下一班的开头（轮换原点移动，后续班次顺延）。
    timetable/monthly 模式：anchor 不起作用，改写当前班次的 run 覆盖
    （manual=True，duty_instance_id=目标），本班次内以目标为准，下一班次
    时钟重新接管。目标不指定时换到轮换顺序里的下一台。
    调用方负责 commit 与审计。
    """
    now = now or datetime.now(_SHANGHAI)
    now_ts = int(now.timestamp())
    members = active_members(db, group.id)
    if len(members) < 1:
        raise ValueError("换班组无启用成员，无法换班")
    picked = actual_duty(db, group, members, now)
    assert picked is not None
    current, slot, run = picked
    if target_instance_id:
        target = next((m for m in members if m.instance_id == target_instance_id), None)
        if target is None:
            raise ValueError("目标实例不在本组启用成员中")
    else:
        idx = next((i for i, m in enumerate(members) if m.instance_id == current.instance_id), 0)
        target = members[(idx + 1) % len(members)]
    if target.instance_id == current.instance_id:
        raise ValueError("目标实例已是当班，无需换班")

    if group.rotation_mode == "hours":
        # 下一台在周期里的累计起点；把 anchor 挪到 now - 该起点，
        # 下一轮 duty_at 算出来正好是目标当班、班次从此刻开始。
        idx = next(i for i, m in enumerate(members) if m.instance_id == target.instance_id)
        cum_before = sum(float(m.hours) for m in members[:idx]) * 3600
        group.anchor_at = int(now_ts - cum_before)
        return target, f"轮换原点已平移，{target.instance_name or target.instance_id} 立即接班"
    # timetable / monthly：改写当前班次的 run 覆盖
    if run is None:
        run = models.ShiftRun(
            group_id=group.id, slot=slot, scheduled_instance_id=current.instance_id,
            duty_instance_id=target.instance_id, phase="switching",
            manual=True, started_at=now_ts, duty_day=_day_key(now),
        )
        db.add(run)
    else:
        run.manual = True
        run.failover = False
        run.failover_from = ""
        run.failover_reason = ""
        run.duty_instance_id = target.instance_id
        run.phase = "switching"
        run.start_attempts = 0
        run.first_attempt_at = None
        run.awaiting_since = None
        run.started_at = now_ts
        run.duty_day = _day_key(now)
        run.ended_at = None
    db.flush()
    return target, f"{target.instance_name or target.instance_id} 已指定为本班次当班"


def reset_breaker(db: Session, group: models.ShiftGroup) -> None:
    """人工重置熔断：清标记，下轮恢复换班。调用方负责 commit 与审计。"""
    group.breaker = False
    group.breaker_reason = None
    group.breaker_at = None
    db.flush()


# ---------------- 换班引擎 ----------------

def _dead_set(run: models.ShiftRun) -> set[str]:
    try:
        raw = json.loads(run.dead_instances or "[]")
        return set(raw) if isinstance(raw, list) else set()
    except (ValueError, TypeError):
        return set()


def _mark_dead(db: Session, run: models.ShiftRun, member: models.ShiftMember,
               reason: str) -> None:
    """判死：本班次内不再尝试该成员，故障转移覆盖到下一台。"""
    dead = _dead_set(run)
    dead.add(member.instance_id)
    run.dead_instances = json.dumps(sorted(dead))
    run.failover = True
    run.failover_from = member.instance_id
    run.failover_reason = reason
    run.awaiting_since = None
    db.flush()


def _reset_month_day_failover(db: Session, group: models.ShiftGroup,
                              run: models.ShiftRun, now_sh: datetime) -> bool:
    """一月一轮按天复位代班：转移原因是 stall 且非手动时，隔天 0 点清掉代班，
    重新请排班表上的当班上线。traffic 原因不清（原当班已烧到阈值，整段都不该
    再让它跑）。返回是否复位。"""
    if group.rotation_mode != "monthly":
        return False
    if not run.failover or run.failover_reason != "stall" or run.manual:
        return False
    today = _day_key(now_sh)
    if not run.duty_day:
        # 升级前发生的转移没有这个字段：补成今天，免得升级那一瞬间把正在代班、
        # 跑得好好的机器换下来。
        run.duty_day = today
        db.flush()
        return False
    if run.duty_day == today:
        return False
    run.failover = False
    run.failover_from = ""
    run.failover_reason = ""
    run.duty_instance_id = run.scheduled_instance_id
    run.phase = "switching"
    run.start_attempts = 0
    run.first_attempt_at = None
    run.awaiting_since = None
    run.dead_instances = "[]"
    run.started_at = int(now_sh.timestamp())
    run.duty_day = today
    run.ended_at = None
    db.flush()
    log.info("CDT 换班一月一轮跨日复位：组 %s 班次 %s 回到排班表当班",
             group.id, run.slot)
    return True


def _candidate_order(members: list[models.ShiftMember],
                     preferred_id: str) -> list[models.ShiftMember]:
    """候选顺序：首选当班优先，其余按轮换顺序从首选之后排起（循环）。"""
    idx = next((i for i, m in enumerate(members) if m.instance_id == preferred_id), 0)
    return members[idx:] + members[:idx]


def _failover_traffic(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
                      run: models.ShiftRun, member: models.ShiftMember) -> None:
    """当班超限转移：首选当班超限时故障转移（reason=traffic），粘性代班到本班次
    结束。只在首次转移时通知一次。"""
    if run.failover and run.failover_reason == "traffic":
        return
    run.failover = True
    run.failover_from = member.instance_id
    run.failover_reason = "traffic"
    run.duty_instance_id = ""
    db.flush()
    _notify_failover(db, tenant, group, member.instance_name or member.instance_id,
                     "下一台", "traffic")
    log.info("CDT 换班当班超限转移 tenant_id=%s group_id=%s instance=%s",
             tenant.id, group.id, member.instance_id)


def _trip_breaker(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
                  run: models.ShiftRun | None, reason: str, now: datetime) -> str:
    """熔断：组内无可用成员。只在首次进入熔断时通知一次。"""
    if not group.breaker:
        group.breaker = True
        group.breaker_reason = reason
        group.breaker_at = now
        write_log(db, None, "aliyun.cdt_shift_breaker",
                  f"CDT 联合换班：{group.name} 熔断——{reason}，换班已暂停，请人工检查后重置熔断")
        _notify_breaker(db, tenant, group, reason)
        log.warning("CDT 换班熔断 tenant_id=%s group_id=%s: %s", tenant.id, group.id, reason)
    if run is not None and run.phase != "breaker":
        run.phase = "breaker"
        run.notes = reason[:500]
    db.flush()
    return "breaker"
    """熔断：组内无可用成员。只在首次进入熔断时通知一次。"""
    if not group.breaker:
        group.breaker = True
        group.breaker_reason = reason
        group.breaker_at = now
        write_log(db, None, "aliyun.cdt_shift_breaker",
                  f"CDT 联合换班：{group.name} 熔断——{reason}，换班已暂停，请人工检查后重置熔断")
        _notify_breaker(db, tenant, group, reason)
        log.warning("CDT 换班熔断 tenant_id=%s group_id=%s: %s", tenant.id, group.id, reason)
    if run is not None and run.phase != "breaker":
        run.phase = "breaker"
        run.notes = reason[:500]
    db.flush()
    return "breaker"


def _settle(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
            run: models.ShiftRun, duty: models.ShiftMember,
            instances: dict, members: list[models.ShiftMember],
            provider, now_ts: int) -> str:
    """当班已 Running：停掉其他在跑的组员，结算本班次，最后同步 DDNS。

    停旧当班失败时不结算（phase 保持 switching，下轮重试停机），避免
    “新当班已跑、旧当班还在跑”的双跑状态被记成已完成。
    换班完成通知只在真正发生过切换时发一次（本班次开过机或停过旧当班）。
    """
    stopped: list[str] = []
    stop_failed: list[str] = []
    for member in members:
        if member.instance_id == duty.instance_id:
            continue
        inst = instances.get(member.instance_id)
        if inst is None or inst.status != ProviderStatus.RUNNING:
            continue
        try:
            provider.stop_instance_with_fallback(member.instance_id, region_id=member.region_id)
            stopped.append(member.instance_name or member.instance_id)
        except ProviderError as exc:
            stop_failed.append(member.instance_name or member.instance_id)
            log.warning("CDT 换班停旧当班失败 tenant_id=%s group_id=%s instance=%s: %s",
                        tenant.id, group.id, member.instance_id, exc.message)
    if stop_failed:
        run.notes = f"停旧当班失败：{'、'.join(stop_failed)}，下轮重试"[:500]
        db.flush()
        return "stop_failed"
    did_work = bool(stopped) or run.start_attempts > 0
    run.phase = "settled"
    run.ended_at = now_ts
    run.awaiting_since = None
    db.flush()
    # 结算后同步 DDNS：组绑定的记录指到新当班。只在真正干过活（停了旧当班或
    # 本班次开过机）时才核查；已结算的班次每轮重进 _settle 只是空转，不重复读
    # Cloudflare（稳态对账本身就是零请求）。
    if did_work:
        try:
            cdt_dns_service.force_verify_dns_for_group(group.id)
        except Exception:  # noqa: BLE001
            log.warning("CDT 换班结算后 DDNS 同步异常 tenant_id=%s group_id=%s",
                        tenant.id, group.id, exc_info=True)
    if stopped:
        # 真正发生过切换（停了旧当班）：记审计 + 发一次换班完成通知。
        # 旧当班的名字优先取 failover_from（被判死/超限的那台），其次取结算前
        # 的 duty_instance_id，都没有时写“上一班”。
        old_id = run.failover_from or ""
        old_name = next((m.instance_name or m.instance_id for m in members
                         if m.instance_id == old_id), "")
        if not old_name:
            prev_id = run.duty_instance_id
            old_name = next((m.instance_name or m.instance_id for m in members
                             if m.instance_id == prev_id and prev_id != duty.instance_id),
                            "上一班")
        run.duty_instance_id = duty.instance_id
        db.flush()
        write_log(db, None, "aliyun.cdt_shift_done",
                  f"CDT 联合换班：{group.name} 当班已由 {old_name} 换为 "
                  f"{duty.instance_name or duty.instance_id}，已停旧当班：{'、'.join(stopped)}")
        _notify_shift_done(db, tenant, group, old_name, duty.instance_name or duty.instance_id)
    else:
        run.duty_instance_id = duty.instance_id
        db.flush()
        if did_work:
            write_log(db, None, "aliyun.cdt_shift_done",
                      f"CDT 联合换班：{group.name} 当班 {duty.instance_name or duty.instance_id}"
                      f" 已拉起并确认运行（本班次无旧当班在跑，不发通知）")
    return "settled"


def _drive_one(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
               run: models.ShiftRun, cand: models.ShiftMember, inst,
               instances: dict, members: list[models.ShiftMember],
               provider, now_ts: int) -> str:
    """对单个候选当班走一轮状态机。返回：settled / started / awaiting /
    start_failed / waiting_dead / dead / unavailable / skipped / stop_failed。

    dead 表示该候选已被判死，调用方应试下一台；unavailable 表示该候选本轮
    不可用（超限守卫拒绝），同样试下一台。
    """
    status = inst.status
    # 运行中：结算（停旧当班 + 同步 DDNS）。已结算且当班没变、也没有其他组员
    # 在跑时直接返回，不重复调 DDNS、不重复写审计。
    if status == ProviderStatus.RUNNING:
        run.awaiting_since = None
        if run.phase == "settled" and run.duty_instance_id == cand.instance_id:
            others_running = any(
                m.instance_id != cand.instance_id
                and instances.get(m.instance_id) is not None
                and instances[m.instance_id].status == ProviderStatus.RUNNING
                for m in members
            )
            if not others_running:
                return "settled"
        return _settle(db, tenant, group, run, cand, instances, members, provider, now_ts)
    # 中间态：等它自己到位。STARTING 超 480 秒宽限仍未 Running 直接判死。
    if status in _INTERMEDIATE:
        if status == ProviderStatus.STARTING:
            if run.awaiting_since is None:
                run.awaiting_since = now_ts
                db.flush()
            elif now_ts - run.awaiting_since > STARTING_GRACE_SEC:
                log.warning("CDT 换班当班实例启动超时 tenant_id=%s group_id=%s instance=%s（STARTING 超 %s 秒）",
                            tenant.id, group.id, cand.instance_id, STARTING_GRACE_SEC)
                _mark_dead(db, run, cand, "stall")
                _notify_failover(db, tenant, group, cand.instance_name or cand.instance_id,
                                 "下一台", "stall")
                return "dead"
        return "awaiting"
    # 已停止：开机前先过超限守卫（与手动开机同款判定），超限不计尝试、直接让位。
    if status in (ProviderStatus.STOPPED, ProviderStatus.TERMINATED):
        run.awaiting_since = None
        allowed, reason = cdt_protection_service.check_manual_start(
            db, tenant, provider, cand.instance_id)
        if not allowed:
            log.info("CDT 换班当班实例超限让位 tenant_id=%s group_id=%s instance=%s",
                     tenant.id, group.id, cand.instance_id)
            return "unavailable"
        # 判死窗口：已试满 3 次但未满 180 秒时不再重复下发，等满 180 秒再判死。
        if run.start_attempts >= DEAD_ATTEMPTS and run.first_attempt_at is not None:
            if now_ts - run.first_attempt_at >= DEAD_WINDOW_SEC:
                _mark_dead(db, run, cand, "stall")
                _notify_failover(db, tenant, group, cand.instance_name or cand.instance_id,
                                 "下一台", "stall")
                return "dead"
            return "waiting_dead"
        try:
            provider.power_instance(cand.instance_id, PowerAction.START, region_id=cand.region_id)
        except ProviderError as exc:
            run.start_attempts += 1
            if run.first_attempt_at is None:
                run.first_attempt_at = now_ts
            db.flush()
            log.warning("CDT 换班开机失败 tenant_id=%s group_id=%s instance=%s: %s",
                        tenant.id, group.id, cand.instance_id, exc.message)
            if run.start_attempts >= DEAD_ATTEMPTS and run.first_attempt_at is not None \
                    and now_ts - run.first_attempt_at >= DEAD_WINDOW_SEC:
                _mark_dead(db, run, cand, "stall")
                _notify_failover(db, tenant, group, cand.instance_name or cand.instance_id,
                                 "下一台", "stall")
                return "dead"
            return "start_failed"
        run.start_attempts += 1
        if run.first_attempt_at is None:
            run.first_attempt_at = now_ts
        run.awaiting_since = now_ts
        if run.start_attempts == 1:
            write_log(db, None, "aliyun.cdt_shift_starting",
                      f"CDT 联合换班：{group.name} 当班 {cand.instance_name or cand.instance_id}"
                      f" 已停机，下发开机指令（等 Running 后再停旧当班）")
        db.flush()
        return "started"
    # 其他未知状态：不动，只记录。
    return "skipped"


def _reconcile_group(db: Session, tenant: models.Tenant, group: models.ShiftGroup,
                     provider, instances: dict, now_sh: datetime) -> str:
    """单组一轮换班。返回动作。调用方负责 commit。"""
    now_ts = int(now_sh.timestamp())
    if group.breaker:
        return "breaker"
    members = active_members(db, group.id)
    if not members:
        return "no_members"
    picked = duty_at(group, members, now_sh)
    if picked is None:
        return "no_duty"
    scheduled, slot = picked
    run = _get_run(db, group.id, slot)
    if run is None:
        run = models.ShiftRun(
            group_id=group.id, slot=slot, scheduled_instance_id=scheduled.instance_id,
            duty_instance_id=scheduled.instance_id, phase="switching",
            started_at=now_ts, duty_day=_day_key(now_sh),
        )
        db.add(run)
        db.flush()
    # 一月一轮：跨日复位代班（先复位再算实际当班，否则复位没意义）。
    if _reset_month_day_failover(db, group, run, now_sh):
        picked = duty_at(group, members, now_sh)
        assert picked is not None
        scheduled, slot = picked
    # 实际当班（含故障转移/手动覆盖）
    actual = actual_duty(db, group, members, now_sh)
    assert actual is not None
    preferred, _slot, _run = actual
    dead = _dead_set(run)
    protections = {
        r.instance_id: r
        for r in db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant.id).all()
    }
    # 候选顺序：实际当班优先，其余按轮换顺序。超限/已判死的跳过（不计尝试）。
    for cand in _candidate_order(members, preferred.instance_id):
        if cand.instance_id in dead:
            continue
        prot = protections.get(cand.instance_id)
        if prot is not None and prot.over_limit:
            if cand.instance_id == preferred.instance_id:
                # 首选当班超限：故障转移（reason=traffic），粘性代班到本班次结束。
                _failover_traffic(db, tenant, group, run, cand)
            continue
        inst = instances.get(cand.instance_id)
        if inst is None:
            # 实例不存在/已释放：配置问题，不是起不来，直接判死（不等 3 次 + 180 秒）。
            _mark_dead(db, run, cand, "stall")
            log.warning("CDT 换班当班实例不存在 tenant_id=%s group_id=%s instance=%s",
                        tenant.id, group.id, cand.instance_id)
            continue
        result = _drive_one(db, tenant, group, run, cand, inst, instances,
                            members, provider, now_ts)
        if result in ("dead", "unavailable"):
            # 判死或超限守卫拒绝：本轮试下一台。超限守卫拒绝且是首选当班时，
            # 同样记一次超限转移（保护行可能还没置位，实时流量已超阈值）。
            if result == "unavailable" and cand.instance_id == preferred.instance_id:
                _failover_traffic(db, tenant, group, run, cand)
            # 尝试计数是按候选记的（判死双条件针对单台），换候选前清零，
            # 免得上一台的次数算到下一台头上。
            run.start_attempts = 0
            run.first_attempt_at = None
            run.awaiting_since = None
            if result == "dead" and run.duty_instance_id == cand.instance_id:
                run.duty_instance_id = ""
            db.flush()
            continue
        return result
    # 全部候选都不可用 → 熔断。
    return _trip_breaker(
        db, tenant, group, run,
        "组内无可用成员（全部超限 / 起不来 / 不存在）", datetime.now())


def _list_instances_by_regions(provider, regions) -> dict:
    """按成员涉及的地域分别拉实例列表后合并（成员可能在非默认地域）。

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
            log.warning("CDT 换班：实例列表查询失败 region=%s: %s", region, exc.message)
    if not out and errors:
        raise ProviderError(3104, f"实例列表查询失败：{errors[0]}", 502)
    return out


def run_shift_for_tenant(tenant_id: int) -> dict:
    """单租户一轮换班检查（同步函数，worker 经 to_thread 调用）。

    流程：拉实例列表 → 逐组走 _reconcile_group（排班 → 故障转移 → 先开后停 →
    结算同步 DDNS）。单组异常不掀翻整轮。返回本轮小结。
    """
    db = SessionLocal()
    try:
        tenant = db.get(models.Tenant, tenant_id)
        if tenant is None:
            return {"tenant_id": tenant_id, "skipped": "tenant not found"}
        try:
            provider = get_provider(tenant)
        except ProviderError as exc:
            log.warning("CDT 换班：租户 provider 初始化失败 tenant_id=%s: %s", tenant_id, exc.message)
            return {"tenant_id": tenant_id, "skipped": exc.message}
        groups = (
            db.query(models.ShiftGroup)
            .filter(models.ShiftGroup.tenant_id == tenant_id,
                    models.ShiftGroup.enabled.is_(True))
            .order_by(models.ShiftGroup.id.asc())
            .all()
        )
        if not groups:
            return {"tenant_id": tenant_id, "checked": 0}
        member_regions = [
            m.region_id
            for m in db.query(models.ShiftMember.region_id)
            .filter(models.ShiftMember.group_id.in_([g.id for g in groups]))
            .all()
            if m.region_id
        ]
        try:
            instances = _list_instances_by_regions(provider, [None, *member_regions])
        except ProviderError as exc:
            log.warning("CDT 换班：实例列表查询失败 tenant_id=%s: %s", tenant_id, exc.message)
            return {"tenant_id": tenant_id, "skipped": exc.message}
        now_sh = datetime.now(_SHANGHAI)
        summary: dict = {"tenant_id": tenant_id, "checked": 0, "settled": 0,
                         "started": 0, "awaiting": 0, "breaker": 0, "failed": 0}
        for group in groups:
            summary["checked"] += 1
            try:
                result = _reconcile_group(db, tenant, group, provider, instances, now_sh)
            except Exception:  # noqa: BLE001 单组异常不掀翻整轮
                log.exception("CDT 换班单组异常 tenant_id=%s group_id=%s", tenant_id, group.id)
                result = "failed"
            if result in summary:
                summary[result] += 1
            db.commit()
        return summary
    finally:
        db.close()


def tenants_with_open_runs(db: Session) -> list[int]:
    """有进行中换班的租户 ID（加速轮用：只对这些租户跑换班检查）。"""
    rows = (
        db.query(models.ShiftGroup.tenant_id)
        .join(models.ShiftRun, models.ShiftRun.group_id == models.ShiftGroup.id)
        .filter(models.ShiftRun.phase.in_(OPEN_RUN_PHASES))
        .distinct()
        .all()
    )
    return [r[0] for r in rows]


# ---------------- 状态总览（给 GET 接口用） ----------------

def _iso(v):
    return v.isoformat() if v is not None else None


def _member_dict(member: models.ShiftMember, inst, over_limit: bool) -> dict:
    return {
        "id": member.id,
        "group_id": member.group_id,
        "instance_id": member.instance_id,
        "instance_name": member.instance_name or (inst.name if inst else member.instance_id),
        "region_id": member.region_id,
        "hours": member.hours,
        "days": member.days,
        "start_time": member.start_time,
        "position": member.position,
        "enabled": bool(member.enabled),
        "instance_status": inst.status.value if inst is not None else None,
        "public_ip": inst.public_ip if inst is not None else None,
        "over_limit": over_limit,
    }


def shift_groups_status(db: Session, tenant: models.Tenant) -> list[dict]:
    """换班组状态总览：每组配实时实例状态 + 当前当班 + 下一班时间 + 进行中班次。"""
    try:
        provider = get_provider(tenant)
    except ProviderError:
        provider = None
    groups = (
        db.query(models.ShiftGroup)
        .filter(models.ShiftGroup.tenant_id == tenant.id)
        .order_by(models.ShiftGroup.id.asc())
        .all()
    )
    try:
        member_regions = [
            m.region_id
            for m in db.query(models.ShiftMember.region_id)
            .filter(models.ShiftMember.group_id.in_([g.id for g in groups]))
            .all()
            if m.region_id
        ]
        instances = (
            _list_instances_by_regions(provider, [None, *member_regions])
            if provider is not None else {}
        )
    except ProviderError:
        instances = {}
    protections = {
        r.instance_id: r
        for r in db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id == tenant.id).all()
    }
    now_sh = datetime.now(_SHANGHAI)
    out = []
    for group in groups:
        members = active_members(db, group.id)
        # 注意：页面要看全部成员（含停用/凭据不合法的），这里单独拉全量。
        all_members = (
            db.query(models.ShiftMember)
            .filter(models.ShiftMember.group_id == group.id)
            .order_by(models.ShiftMember.position.asc(), models.ShiftMember.id.asc())
            .all()
        )
        picked = actual_duty(db, group, members, now_sh) if members else None
        nxt = next_switch_at(group, members, now_sh) if members else None
        open_run = (
            db.query(models.ShiftRun)
            .filter(models.ShiftRun.group_id == group.id,
                    models.ShiftRun.phase.in_(OPEN_RUN_PHASES))
            .order_by(models.ShiftRun.slot.desc())
            .first()
        )
        out.append({
            "id": group.id,
            "tenant_id": group.tenant_id,
            "name": group.name,
            "rotation_mode": group.rotation_mode,
            "rotation_mode_label": ROTATION_MODE_LABELS.get(group.rotation_mode, group.rotation_mode),
            "anchor_at": group.anchor_at,
            "enabled": bool(group.enabled),
            "breaker": bool(group.breaker),
            "breaker_reason": group.breaker_reason,
            "breaker_at": _iso(group.breaker_at),
            "member_count": len(all_members),
            "current_duty_instance_id": picked[0].instance_id if picked else None,
            "current_duty_instance_name": (picked[0].instance_name or picked[0].instance_id) if picked else None,
            "current_slot": picked[1] if picked else None,
            "next_switch_at": nxt,
            "open_run_phase": open_run.phase if open_run else None,
            "open_run_slot": open_run.slot if open_run else None,
            "members": [
                _member_dict(
                    m, instances.get(m.instance_id),
                    bool(protections.get(m.instance_id)
                         and protections[m.instance_id].over_limit),
                )
                for m in all_members
            ],
            "created_at": _iso(group.created_at),
            "updated_at": _iso(group.updated_at),
        })
    return out


def shift_runs(db: Session, group_id: int, limit: int = 50) -> list[dict]:
    """换班历史：最近的班次记录（按班次开始时间倒序）。"""
    rows = (
        db.query(models.ShiftRun)
        .filter(models.ShiftRun.group_id == group_id)
        .order_by(models.ShiftRun.slot.desc())
        .limit(max(1, min(limit, 200)))
        .all()
    )
    return [{
        "group_id": r.group_id,
        "slot": r.slot,
        "scheduled_instance_id": r.scheduled_instance_id,
        "duty_instance_id": r.duty_instance_id,
        "phase": r.phase,
        "failover": bool(r.failover),
        "failover_from": r.failover_from,
        "failover_reason": r.failover_reason,
        "manual": bool(r.manual),
        "start_attempts": r.start_attempts,
        "started_at": r.started_at,
        "ended_at": r.ended_at,
        "notes": r.notes,
    } for r in rows]
