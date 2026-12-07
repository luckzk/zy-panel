"""CDT 流量均衡服务：整点评估 + 按流量差值轮换（组内同一时间只跑一台）。

设计要点（对照参考实现 cdt-management 的 balance.py，按 zy-panel 现有风格重写，
只保留语义）：
- 评估整点触发：评估周期 1/3/6/12/24 小时，每个周期边界评估一次；未到边界
  的轮询零云 API 调用（只查库内 last_eval_slot）。手动立即评估可越过边界。
- 流量是账号级：成员的“已用流量”就是它所属账号的池流量（resolve_cdt_traffic），
  所以同一组内一账号只能有一台（建成员时校验）；读不到流量的成员本轮视为
  未知，绝不向未知成员切换。
- 切换条件：跑着的成员已用 - 最低成员已用 >= 差值阈值（默认 10 GB），且跑着
  的成员已连续跑满 min_duty（固定 30 分钟）。切换顺序：先开最低流量的成员、
  等它 Running 再停旧的，最后同步 DDNS——与换班 settle 同款顺序。
- 超限只停不拉：均衡器绝不启动超限成员。在跑成员超限时，保护 worker（Batch 2）
  负责停机；均衡器若有可用的低流量成员就换过去（起跑的成员没在跑，min_duty
  不拦），没有可用成员才记耗尽并通知一次——耗尽的定义是“无可用成员”，不是
  “在跑成员超限”。耗尽后每小时复查一次，人工重置。
- 耗尽/切换/评估的状态机靠 BalanceRun 落库：切换跨轮进行时 run.phase 保持
  switching，加速轮每 10 秒推进；事件确认用简化版（每轮状态比对收尾，无 5 秒
  确认轮询，与 Batch 3/4/5 一致）。
- 一台实例最多只属于一个流程（保活 / 一个换班组 / 一个均衡组），互斥校验见
  cdt_keepalive_service.instance_in_group 与建成员时的校验。
- 成员“下班后”设置 off_duty_action：'stop'（默认）被换下来后停机，
  'keep_running' 被换下来后保持运行。切换收尾与“多台在跑”纠正只停 'stop'
  的成员；流量保护超限停机不读此字段（保护最高优先级，照停）。建组时不做
  状态摆正。手动切换跳过差值阈值与 min_duty，其余守卫（超限/读数未知/
  实例不存在）与切换顺序不变，完成通知仍走 balance 类别。
"""
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..db import models
from ..db.session import SessionLocal
from ..providers import get_provider
from ..providers.aliyun import CDT_POOL_QUOTAS, cdt_pool_of
from ..providers.base import PowerAction, ProviderError, ProviderStatus
from . import cdt_dns_service
from . import cdt_protection_service
from .notification_service import send_to_all

log = logging.getLogger(__name__)

# 全部评估时刻都按上海时区算（跟调度器时区、计费月口径一致）
_SHANGHAI = ZoneInfo("Asia/Shanghai")

# 评估周期（小时）：只允许这几个值，评估在周期整点边界触发
EVAL_PERIODS = (1, 3, 6, 12, 24)
DEFAULT_EVAL_PERIOD_HOURS = 6
# 差值阈值默认值（GB）：跑着的比最低的超出这么多才换
DEFAULT_DIFF_THRESHOLD_GB = 10.0
# min_duty：刚拉起的机器至少跑满这么久才允许换走——参考实现固定 30 分钟，
# API 不开放改这个值，列上留着只是为了以后有据可查。
MIN_DUTY_MINUTES = 30
# 切换失败放弃阈值：对同一目标开机失败 3 次就放弃本轮切换，下一评估点重试
SWITCH_START_ATTEMPTS = 3
# 耗尽复查间隔（秒）：进入耗尽后每小时复查一次，不刷评估、不重复通知
EXHAUSTED_RETRY_SEC = 3600
# 成员“下班后”动作：stop 被换下来后停机（默认）/ keep_running 保持运行
OFF_DUTY_ACTIONS = ("stop", "keep_running")
DEFAULT_OFF_DUTY_ACTION = "stop"

# 组阶段：idle 空闲 / evaluating 评估中 / switching 切换中 / exhausted 耗尽 / disabled 已停用
BALANCE_PHASES = ("idle", "evaluating", "switching", "exhausted", "disabled")
# 评估运行记录阶段
RUN_PHASES = ("evaluated", "switching", "settled", "exhausted", "skipped", "error")
OPEN_RUN_PHASES = ("switching",)
TERMINAL_RUN_PHASES = ("evaluated", "settled", "exhausted", "skipped", "error")

_INTERMEDIATE = {ProviderStatus.STARTING, ProviderStatus.PENDING, ProviderStatus.STOPPING}


def eval_slot(now_sh: datetime, period_hours: int) -> int:
    """当前时刻所属的评估整点边界（unix 秒）。周期 3 小时 → 边界在 0/3/6/9…点。"""
    midnight = now_sh.replace(hour=0, minute=0, second=0, microsecond=0)
    mins = (now_sh - midnight).total_seconds() / 60
    period_mins = period_hours * 60
    slot_mins = int(mins // period_mins) * period_mins
    return int((midnight + timedelta(minutes=slot_mins)).timestamp())


def next_eval_at(group: models.BalanceGroup, now_sh: datetime) -> int:
    """下次评估边界（unix 秒）。"""
    return eval_slot(now_sh, group.eval_period_hours) + group.eval_period_hours * 3600


def active_members(db: Session, group_id: int) -> list[models.BalanceMember]:
    """启用的成员，按 position 顺序。"""
    return (
        db.query(models.BalanceMember)
        .filter(models.BalanceMember.group_id == group_id,
                models.BalanceMember.enabled.is_(True))
        .order_by(models.BalanceMember.position.asc(), models.BalanceMember.id.asc())
        .all()
    )


# ---------------- 校验 ----------------

def validate_group(eval_period_hours: int | None,
                   diff_threshold_gb: float | None) -> str | None:
    """校验组配置，返回错误文案（合法返回 None）。"""
    if eval_period_hours is not None and eval_period_hours not in EVAL_PERIODS:
        return f"评估周期须为 {' / '.join(str(p) for p in EVAL_PERIODS)} 小时"
    if diff_threshold_gb is not None and not (0 < diff_threshold_gb <= 1000):
        return "差值阈值须大于 0 GB（建议 10 GB 左右）"
    return None


def validate_member_account(db: Session, group_id: int, tenant_id: int) -> str | None:
    """一账号一台校验：同一组内已有该租户的成员时拒绝。返回错误文案（合法 None）。

    CDT 流量是账号级：同账号两台读同一个数，轮换没有意义，必须分属不同账号。
    """
    clash = (
        db.query(models.BalanceMember)
        .filter(models.BalanceMember.group_id == group_id,
                models.BalanceMember.tenant_id == tenant_id)
        .first()
    )
    if clash is not None:
        return "均衡组内一账号只能有一台：该账号已有成员在组里（CDT 流量是账号级，同账号两台读同一个数，无法轮换）"
    return None


def validate_off_duty_action(value: str | None) -> str | None:
    """校验成员“下班后”动作，返回错误文案（合法/未传返回 None）。"""
    if value is not None and value not in OFF_DUTY_ACTIONS:
        return "下班后动作须为 stop（停机）或 keep_running（保持运行）"
    return None


def off_duty_action_of(member: models.BalanceMember) -> str:
    """成员的下班后动作（老数据为空/未知值一律按默认停机处理）。"""
    return "keep_running" if getattr(member, "off_duty_action", None) == "keep_running" else "stop"


class ManualSwitchError(ValueError):
    """手动切换被拒绝：带业务错误码与 HTTP 状态，路由层原样返回，不静默。"""

    def __init__(self, message: str, code: int = 3002, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


# ---------------- 通知 ----------------

def _notify(db: Session, tenant: models.Tenant, title: str, body: str, event: str) -> None:
    try:
        send_to_all(title, body, event=event)
    except Exception:  # noqa: BLE001 通知失败不影响均衡流程
        log.warning("CDT 均衡通知发送异常 tenant_id=%s title=%s", tenant.id, title, exc_info=True)


def _notify_switch(db: Session, tenant: models.Tenant, group: models.BalanceGroup,
                   old_name: str, new_name: str,
                   old_used: float | None, new_used: float | None,
                   kept_running: list[str] | None = None) -> None:
    old_part = f"（当月已用 {old_used:.2f} GB）" if old_used is not None else "（当月已用读数未知）"
    new_part = f"（当月已用 {new_used:.2f} GB）" if new_used is not None else "（当月已用读数未知）"
    if kept_running:
        handling = (f"新当班已确认运行，DNS 已同步；{'、'.join(kept_running)} "
                    f"按「下班后保持运行」未停机，其余下班成员已按设置停机")
    else:
        handling = "新当班已确认运行，旧当班已停机，DNS 已同步"
    _notify(db, tenant, "CDT 流量均衡切换",
            f"租户：{tenant.name}\n均衡组：{group.name}\n"
            f"当班已由 {old_name}{old_part}换为 {new_name}{new_part}\n"
            f"处理：{handling}", event="balance")


def _notify_exhausted(db: Session, tenant: models.Tenant, group: models.BalanceGroup,
                      reason: str) -> None:
    _notify(db, tenant, "CDT 流量均衡耗尽",
            f"租户：{tenant.name}\n均衡组：{group.name}\n"
            f"耗尽原因：{reason}\n处理：组内已无可用成员，均衡已暂停，每小时复查一次，请人工检查后重置",
            event="balance_error")


# ---------------- 流量 ----------------

def _member_traffic(db: Session, member: models.BalanceMember, tenant: models.Tenant | None,
                    protections: dict) -> dict:
    """单成员的流量画像：{used_gb, source, readable, quota, threshold, over_limit}。

    readable 为 False = 本月无可用读数（source=new_month_zero），本轮视为未知，
    绝不向它切换；used_gb 此时是 0.0 的占位值，比较时不能用。over_limit 看
    保护行的持久标记或已用 >= 阈值（二者任一成立都算不可用）。
    """
    if tenant is None:
        return {"used_gb": 0.0, "source": "unknown", "readable": False,
                "quota": 0.0, "threshold": 0.0, "over_limit": True}
    pool = cdt_pool_of(tenant.region or "")
    quota = CDT_POOL_QUOTAS[pool]
    resolved = cdt_protection_service.resolve_cdt_traffic(db, tenant.id, pool)
    used = float(resolved["used_gb"])
    readable = resolved["source"] in ("live", "reused")
    row = protections.get((tenant.id, member.instance_id))
    threshold = cdt_protection_service.effective_threshold(row, quota)
    over_limit = bool(row is not None and row.over_limit) or (
        readable and used >= threshold)
    return {"used_gb": used, "source": resolved["source"], "readable": readable,
            "quota": quota, "threshold": threshold, "over_limit": over_limit}


def _load_protections(db: Session, tenant_ids: set[int]) -> dict:
    rows = (
        db.query(models.CdtProtection)
        .filter(models.CdtProtection.tenant_id.in_(list(tenant_ids)))
        .all()
    )
    return {(r.tenant_id, r.instance_id): r for r in rows}


def _load_context(db: Session, group: models.BalanceGroup):
    """建 provider 与实例快照：按成员租户分组，每租户只建一次 provider。

    返回 (providers, instances_by_tenant, tenants)：provider 初始化失败的租户
    只记空实例表，成员状态按“查不到”处理，不掀翻整轮。
    """
    members = active_members(db, group.id)
    tenant_ids = {m.tenant_id for m in members} | {group.tenant_id}
    # 成员可能在非默认地域：每租户按涉及的地域分别拉列表后合并。
    regions_by_tenant: dict[int, list[str | None]] = {}
    for m in members:
        regions_by_tenant.setdefault(m.tenant_id, [])
        if m.region_id and m.region_id not in regions_by_tenant[m.tenant_id]:
            regions_by_tenant[m.tenant_id].append(m.region_id)
    providers: dict = {}
    instances: dict[int, dict] = {}
    tenants: dict[int, models.Tenant] = {}
    for tid in sorted(tenant_ids):
        tenant = db.get(models.Tenant, tid)
        if tenant is None:
            instances[tid] = {}
            continue
        tenants[tid] = tenant
        try:
            provider = get_provider(tenant)
            providers[tid] = provider
            merged: dict = {}
            for region in [None, *regions_by_tenant.get(tid, [])]:
                try:
                    for inst in provider.list_instances(region_id=region):
                        merged.setdefault(inst.id, inst)
                except ProviderError as exc:
                    log.warning("CDT 均衡：实例列表查询失败 tenant_id=%s region=%s: %s",
                                tid, region, exc.message)
            instances[tid] = merged
        except ProviderError as exc:
            log.warning("CDT 均衡：租户 provider 初始化失败 tenant_id=%s: %s", tid, exc.message)
            instances[tid] = {}
    return providers, instances, tenants


# ---------------- 状态总览 ----------------

def _get_run(db: Session, group_id: int, slot: int) -> models.BalanceRun | None:
    return (
        db.query(models.BalanceRun)
        .filter(models.BalanceRun.group_id == group_id, models.BalanceRun.slot == slot)
        .first()
    )


def _open_switch_run(db: Session, group_id: int) -> models.BalanceRun | None:
    """进行中的切换（任意班次）：主轮询与加速轮都先看它，避免一轮里开两个切换。"""
    return (
        db.query(models.BalanceRun)
        .filter(models.BalanceRun.group_id == group_id,
                models.BalanceRun.phase.in_(OPEN_RUN_PHASES))
        .order_by(models.BalanceRun.slot.desc())
        .first()
    )


def has_open_switch(db: Session) -> bool:
    """任意组有进行中切换（加速轮的门：没有就零云 API 调用）。"""
    return (
        db.query(models.BalanceRun)
        .filter(models.BalanceRun.phase.in_(OPEN_RUN_PHASES))
        .first()
    ) is not None


def group_phase(db: Session, group: models.BalanceGroup) -> str:
    """组当前阶段（算出来的，不另存）：停用 > 耗尽 > 切换中 > 空闲。"""
    if not group.enabled:
        return "disabled"
    if group.exhausted:
        return "exhausted"
    if _open_switch_run(db, group.id) is not None:
        return "switching"
    return "idle"


def _pick_duty(group: models.BalanceGroup,
               running: list[tuple[models.BalanceMember, dict]],
               ) -> models.BalanceMember | None:
    """多台在跑时谁是当班：优先引擎记录的当班（running_instance_id）；
    记录的当班没在跑时，优先下班后停机的在跑成员（它在跑多半就是当班，
    保持运行的成员在跑不代表当班），再按流量最低、顺序取。"""
    if not running:
        return None
    for member, _traffic in running:
        if member.instance_id == group.running_instance_id:
            return member
    stop_running = [(m, t) for m, t in running if off_duty_action_of(m) == "stop"]
    pool = stop_running or running
    pool = sorted(pool, key=lambda x: (x[1]["used_gb"] if x[1]["readable"] else float("inf"),
                                       x[0].position))
    return pool[0][0]


def current_running_instance(db: Session, group: models.BalanceGroup,
                             ) -> tuple[str | None, int | None, str]:
    """给 DDNS 用：组内此刻的当班成员。(instance_id, tenant_id, 拿不到的原因）。

    当班判定见 _pick_duty：下班后保持运行的待机成员即使在跑、流量更低，
    也不抢当班（域名只指当班）。没有在跑的返回 None。
    """
    members = active_members(db, group.id)
    if not members:
        return None, None, "均衡组无启用成员"
    _providers, instances, tenants = _load_context(db, group)
    protections = _load_protections(db, {m.tenant_id for m in members})
    running = []
    for member in members:
        inst = instances.get(member.tenant_id, {}).get(member.instance_id)
        if inst is not None and inst.status == ProviderStatus.RUNNING:
            traffic = _member_traffic(db, member, tenants.get(member.tenant_id), protections)
            running.append((member, traffic))
    if not running:
        return None, None, "均衡组内无在跑成员"
    member = _pick_duty(group, running)
    assert member is not None
    return member.instance_id, member.tenant_id, ""


# ---------------- 耗尽 ----------------

def reset_exhausted(db: Session, group: models.BalanceGroup) -> None:
    """人工重置耗尽：清标记，下轮恢复评估。调用方负责 commit 与审计。"""
    group.exhausted = False
    group.exhausted_reason = None
    group.exhausted_at = None
    db.flush()


def _trip_exhausted(db: Session, tenant: models.Tenant, group: models.BalanceGroup,
                    run: models.BalanceRun | None, reason: str, now: datetime) -> str:
    """耗尽：组内无可用成员。只在首次进入耗尽时通知一次；复查仍无可用成员时
    只刷新 exhausted_at（下一小时再查），不重复通知。"""
    if not group.exhausted:
        group.exhausted = True
        group.exhausted_reason = reason
        group.exhausted_at = now
        write_log(db, None, "aliyun.cdt_balance_exhausted",
                  f"CDT 流量均衡：{group.name} 耗尽——{reason}，均衡已暂停，每小时复查一次")
        _notify_exhausted(db, tenant, group, reason)
        log.warning("CDT 均衡耗尽 tenant_id=%s group_id=%s: %s", tenant.id, group.id, reason)
    else:
        group.exhausted_at = now
    if run is not None and run.phase != "exhausted":
        run.phase = "exhausted"
        run.notes = reason[:500]
    db.flush()
    return "exhausted"


# ---------------- 切换引擎 ----------------

def _drive_switch(db: Session, tenant: models.Tenant, group: models.BalanceGroup,
                  run: models.BalanceRun, members: list[models.BalanceMember],
                  providers: dict, instances: dict, tenants: dict,
                  protections: dict, now_ts: int, *, lock_target: bool = False) -> str:
    """推进一次进行中的切换。返回：settled / started / awaiting / start_failed /
    error（放弃本轮切换，下一评估点重试）。

    目标已 Running → 同步 DDNS、按“下班后”设置处理其他成员，结算；目标中间态
    → 等；目标已停 → 先过开机守卫（超限直接换下一个可用候选），开机失败 3 次
    放弃。lock_target=True（手动指定目标时）不换候选：目标不可用就明确报错，
    不悄悄切到另一台。
    """
    target_id = run.target_instance_id
    target = next((m for m in members if m.instance_id == target_id), None)
    if target is None:
        run.phase = "error"
        run.notes = "切换目标已不在组内，放弃本轮切换"
        db.flush()
        return "error"
    inst = instances.get(target.tenant_id, {}).get(target_id)
    if inst is None:
        if lock_target:
            run.phase = "error"
            run.notes = "手动切换目标实例不存在（可能已释放），已取消本次手动切换"
            db.flush()
            return "error"
        # 目标实例已释放：换下一个可用候选；没有就放弃。
        nxt = _pick_lowest_usable(db, members, tenants, protections, instances,
                                  exclude={target_id})
        if nxt is None:
            run.phase = "error"
            run.notes = "切换目标实例不存在，且无其他可用成员，放弃本轮切换"
            db.flush()
            return "error"
        run.target_instance_id = nxt.instance_id
        run.start_attempts = 0
        db.flush()
        return _drive_switch(db, tenant, group, run, members, providers, instances,
                             tenants, protections, now_ts, lock_target=lock_target)
    status = inst.status
    if status == ProviderStatus.RUNNING:
        return _settle_switch(db, tenant, group, run, target, members, instances,
                              providers, tenants, protections, now_ts)
    if status in _INTERMEDIATE:
        return "awaiting"
    if status in (ProviderStatus.STOPPED, ProviderStatus.TERMINATED):
        if status == ProviderStatus.TERMINATED:
            if lock_target:
                run.phase = "error"
                run.notes = "手动切换目标实例已释放，已取消本次手动切换"
                db.flush()
                return "error"
            # 已释放的实例开不起来：直接换下一个候选，不烧开机尝试。
            nxt = _pick_lowest_usable(db, members, tenants, protections, instances,
                                      exclude={target_id})
            if nxt is None:
                run.phase = "error"
                run.notes = "切换目标实例已释放，且无其他可用成员，放弃本轮切换"
                db.flush()
                return "error"
            run.target_instance_id = nxt.instance_id
            run.start_attempts = 0
            db.flush()
            return _drive_switch(db, tenant, group, run, members, providers, instances,
                                 tenants, protections, now_ts, lock_target=lock_target)
        # 开机前先过超限守卫（与手动开机同款判定）：拒绝就换下一个候选。
        provider = providers.get(target.tenant_id)
        if provider is None:
            run.phase = "error"
            run.notes = "切换目标租户 provider 初始化失败，放弃本轮切换"
            db.flush()
            return "error"
        allowed, _reason = cdt_protection_service.check_manual_start(
            db, tenants[target.tenant_id], provider, target_id)
        if not allowed:
            if lock_target:
                run.phase = "error"
                run.notes = f"手动切换目标流量已超限，已取消本次手动切换：{_reason}"[:500]
                db.flush()
                return "error"
            log.info("CDT 均衡切换目标超限让位 tenant_id=%s group_id=%s instance=%s",
                     target.tenant_id, group.id, target_id)
            nxt = _pick_lowest_usable(db, members, tenants, protections, instances,
                                      exclude={target_id})
            if nxt is None:
                run.phase = "error"
                run.notes = "切换目标超限，且无其他可用成员，放弃本轮切换"
                db.flush()
                return "error"
            run.target_instance_id = nxt.instance_id
            run.start_attempts = 0
            db.flush()
            return _drive_switch(db, tenant, group, run, members, providers,
                                 instances, tenants, protections, now_ts,
                                 lock_target=lock_target)
        if run.start_attempts >= SWITCH_START_ATTEMPTS:
            run.phase = "error"
            run.notes = f"切换目标开机失败 {run.start_attempts} 次，放弃本轮切换，下一评估点重试"
            db.flush()
            return "error"
        try:
            provider.power_instance(target_id, PowerAction.START, region_id=target.region_id)
        except ProviderError as exc:
            run.start_attempts += 1
            db.flush()
            log.warning("CDT 均衡切换开机失败 tenant_id=%s group_id=%s instance=%s: %s",
                        target.tenant_id, group.id, target_id, exc.message)
            if run.start_attempts >= SWITCH_START_ATTEMPTS:
                run.phase = "error"
                run.notes = f"切换目标开机失败 {run.start_attempts} 次，放弃本轮切换，下一评估点重试"
                db.flush()
                return "error"
            return "start_failed"
        except Exception as exc:  # noqa: BLE001 provider 未初始化等异常也按开机失败记
            run.start_attempts += 1
            db.flush()
            log.warning("CDT 均衡切换开机异常 tenant_id=%s group_id=%s instance=%s: %s",
                        target.tenant_id, group.id, target_id, exc)
            return "start_failed"
        run.start_attempts += 1
        if run.start_attempts == 1:
            write_log(db, None, "aliyun.cdt_balance_starting",
                      f"CDT 流量均衡：{group.name} 切换目标 {target.instance_name or target_id}"
                      f" 已停机，下发开机指令（等 Running 后再停旧当班）")
        db.flush()
        return "started"
    return "skipped"


def _settle_switch(db: Session, tenant: models.Tenant, group: models.BalanceGroup,
                   run: models.BalanceRun, target: models.BalanceMember,
                   members: list[models.BalanceMember], instances: dict,
                   providers: dict, tenants: dict, protections: dict,
                   now_ts: int) -> str:
    """目标已 Running：先记新当班并同步 DDNS，再按“下班后”设置处理其余成员
    （只停 off_duty_action='stop' 的，'keep_running' 的不动），最后结算。

    停机失败时不结算（phase 保持 switching，下轮重试停机），避免双跑被记成
    已完成；当班已记为目标、DDNS 已切过去，重试只补停机。切换完成通知只在
    真正发生过切换时发一次，走 balance 类别。
    """
    old_id = run.running_instance_id
    old_member = next((m for m in members if m.instance_id == old_id), None)
    old_name = (old_member.instance_name or old_member.instance_id) if old_member else "上一台"
    # 先把当班记为目标并提交：DDNS 核查走新会话读库，不提交它看到的还是旧当班，
    # 手动切到用量更高的指定成员 / 有保持运行的低流量待机时域名会被指回去。
    group.running_instance_id = target.instance_id
    group.running_since = now_ts
    db.flush()
    db.commit()
    try:
        cdt_dns_service.force_verify_dns_for_balance(group.id)
    except Exception:  # noqa: BLE001
        log.warning("CDT 均衡结算后 DDNS 同步异常 tenant_id=%s group_id=%s",
                    tenant.id, group.id, exc_info=True)
    stopped: list[str] = []
    kept_running: list[str] = []
    stop_failed: list[str] = []
    for member in members:
        if member.instance_id == target.instance_id:
            continue
        inst = instances.get(member.tenant_id, {}).get(member.instance_id)
        if inst is None or inst.status != ProviderStatus.RUNNING:
            continue
        if off_duty_action_of(member) == "keep_running":
            kept_running.append(member.instance_name or member.instance_id)
            continue
        provider = providers.get(member.tenant_id)
        if provider is None:
            stop_failed.append(member.instance_name or member.instance_id)
            continue
        try:
            provider.stop_instance_with_fallback(member.instance_id, region_id=member.region_id)
            stopped.append(member.instance_name or member.instance_id)
        except ProviderError as exc:
            stop_failed.append(member.instance_name or member.instance_id)
            log.warning("CDT 均衡停旧当班失败 tenant_id=%s group_id=%s instance=%s: %s",
                        member.tenant_id, group.id, member.instance_id, exc.message)
    if stop_failed:
        run.notes = f"停旧当班失败：{'、'.join(stop_failed)}，下轮重试"[:500]
        db.flush()
        return "stop_failed"
    # 通知里写两边的真实已用流量（读不到时写 None，文案里就不写数字，不编数）。
    old_used = None
    new_used = None
    if old_member is not None:
        old_traffic = _member_traffic(db, old_member, tenants.get(old_member.tenant_id),
                                      protections)
        if old_traffic["readable"]:
            old_used = old_traffic["used_gb"]
    new_traffic = _member_traffic(db, target, tenants.get(target.tenant_id), protections)
    if new_traffic["readable"]:
        new_used = new_traffic["used_gb"]
    run.phase = "settled"
    run.ended_at = now_ts
    db.flush()
    kept_part = (f"，保持运行未停：{'、'.join(kept_running)}" if kept_running else "")
    if old_id and old_id != target.instance_id:
        # 真正发生过切换（旧当班换了人）：记审计 + 发一次切换通知。
        write_log(db, None, "aliyun.cdt_balance_switch",
                  f"CDT 流量均衡：{group.name} 当班已由 {old_name} 换为 "
                  f"{target.instance_name or target.instance_id}，已停旧当班："
                  f"{'、'.join(stopped) if stopped else '无（旧当班已停）'}{kept_part}")
        _notify_switch(db, tenant, group, old_name,
                       target.instance_name or target.instance_id, old_used, new_used,
                       kept_running=kept_running)
    else:
        write_log(db, None, "aliyun.cdt_balance_switch",
                  f"CDT 流量均衡：{group.name} 当班 {target.instance_name or target.instance_id}"
                  f" 已拉起并确认运行（本轮无旧当班在跑，不发通知）{kept_part}")
    return "settled"


def _pick_lowest_usable(db: Session, members: list[models.BalanceMember],
                        tenants: dict, protections: dict, instances: dict,
                        exclude: set[str] | None = None) -> models.BalanceMember | None:
    """可用的最低流量成员：流量可读、未超限、实例存在且未释放。按流量升序、
    顺序升序取第一台。exclude 里的实例不参与（切换目标让位时用）。"""
    exclude = exclude or set()
    best: models.BalanceMember | None = None
    best_used = float("inf")
    for member in members:
        if member.instance_id in exclude:
            continue
        inst = instances.get(member.tenant_id, {}).get(member.instance_id)
        if inst is None or inst.status == ProviderStatus.TERMINATED:
            continue
        traffic = _member_traffic(db, member, tenants.get(member.tenant_id), protections)
        if not traffic["readable"] or traffic["over_limit"]:
            continue
        if traffic["used_gb"] < best_used:
            best = member
            best_used = traffic["used_gb"]
    return best


def _reconcile_group(db: Session, group: models.BalanceGroup,
                     now_sh: datetime, *, force: bool = False) -> str:
    """单组一轮均衡。返回动作。调用方负责 commit。

    顺序：耗尽复查 → 进行中切换优先推进 → 未到评估点直接返回（零云 API）
    → 评估（建 run 行）→ 按需切换 / 耗尽 / 跳过。
    """
    now_ts = int(now_sh.timestamp())
    # 耗尽复查用系统本地 naive 时间算：exhausted_at 存的就是 naive 的 datetime.now()，
    # 拿上海挂钟去减会差出时区偏移（本机 UTC 时会多算 8 小时）。
    now_naive = datetime.now()
    recheck = False
    if group.exhausted and not force:
        # 耗尽后每小时复查一次：到了复查点先清标记再评估（越过整点边界，相当于
        # 一次强制评估）；没到就等着，不刷评估。
        last = group.exhausted_at
        if last is None or (now_naive - last).total_seconds() >= EXHAUSTED_RETRY_SEC:
            log.info("CDT 均衡耗尽复查 tenant_id=%s group_id=%s", group.tenant_id, group.id)
            reset_exhausted(db, group)
            recheck = True
        else:
            return "exhausted_wait"
    open_run = _open_switch_run(db, group.id)
    if open_run is not None:
        # 有进行中的切换：先把它推进完，本轮不做新评估。
        _providers, instances, tenants = _load_context(db, group)
        protections = _load_protections(db, {m.tenant_id for m in active_members(db, group.id)})
        return _drive_switch(db, db.get(models.Tenant, group.tenant_id),
                             group, open_run, active_members(db, group.id),
                             _providers, instances, tenants, protections, now_ts)
    slot = eval_slot(now_sh, group.eval_period_hours)
    if not force and not recheck and group.last_eval_slot == slot:
        return "not_due"
    members = active_members(db, group.id)
    if not members:
        return "no_members"
    # 建本轮评估行（手动立即评估越过整点边界时也用当前边界当 slot）。
    run = _get_run(db, group.id, slot)
    if run is None:
        run = models.BalanceRun(
            group_id=group.id, slot=slot, phase="evaluating", started_at=now_ts)
        db.add(run)
        db.flush()
    elif run.phase in TERMINAL_RUN_PHASES and not force and not recheck:
        return "already_evaluated"
    else:
        run.phase = "evaluating"
        run.started_at = now_ts
        run.ended_at = None
        run.target_instance_id = ""
        run.start_attempts = 0
        run.notes = None
        db.flush()
    group.last_eval_slot = slot
    _providers, instances, tenants = _load_context(db, group)
    protections = _load_protections(db, {m.tenant_id for m in members})
    owner = db.get(models.Tenant, group.tenant_id)
    return _evaluate(db, owner, group, run, members, _providers, instances,
                     tenants, protections, now_ts)


def _evaluate(db: Session, owner: models.Tenant, group: models.BalanceGroup,
              run: models.BalanceRun, members: list[models.BalanceMember],
              providers: dict, instances: dict, tenants: dict,
              protections: dict, now_ts: int) -> str:
    """一次评估：算流量画像 → 定在跑成员 → 按需切换 / 耗尽 / 跳过。"""
    # 有成员正在启停：等状态稳定，本轮不决策。
    for member in members:
        inst = instances.get(member.tenant_id, {}).get(member.instance_id)
        if inst is not None and inst.status in _INTERMEDIATE:
            run.phase = "skipped"
            run.notes = "有成员正在启停，等待状态稳定，本轮不评估"
            run.ended_at = now_ts
            db.flush()
            return "skipped"
    # 各成员流量画像
    traffic = {m.instance_id: _member_traffic(db, m, tenants.get(m.tenant_id), protections)
               for m in members}
    running = [m for m in members
               if (instances.get(m.tenant_id, {}).get(m.instance_id) is not None
                   and instances[m.tenant_id][m.instance_id].status == ProviderStatus.RUNNING)]
    # 组内多台在跑：先纠正到只留当班一台——当班判定见 _pick_duty（保持运行的
    # 待机不抢当班），其余只停下班后停机的，保持运行的不动。切换决策随后按
    # 当班算。
    if len(running) > 1:
        keeper = _pick_duty(group, [(m, traffic[m.instance_id]) for m in running])
        assert keeper is not None
        for extra in running:
            if extra.instance_id == keeper.instance_id:
                continue
            if off_duty_action_of(extra) == "keep_running":
                continue
            provider = providers.get(extra.tenant_id)
            if provider is None:
                continue
            try:
                provider.stop_instance_with_fallback(extra.instance_id, region_id=extra.region_id)
                write_log(db, None, "aliyun.cdt_balance_extra_stop",
                          f"CDT 流量均衡：{group.name} 组内多台在跑，已停掉 "
                          f"{extra.instance_name or extra.instance_id}，仅保留 "
                          f"{keeper.instance_name or keeper.instance_id}")
            except ProviderError as exc:
                log.warning("CDT 均衡停多余在跑成员失败 group_id=%s instance=%s: %s",
                            group.id, extra.instance_id, exc.message)
        running = [keeper]
    run.running_instance_id = running[0].instance_id if running else ""
    usable = [m for m in members
              if traffic[m.instance_id]["readable"]
              and not traffic[m.instance_id]["over_limit"]
              and instances.get(m.tenant_id, {}).get(m.instance_id) is not None
              and instances[m.tenant_id][m.instance_id].status != ProviderStatus.TERMINATED]
    if not usable:
        # 没有可用成员：读数全是未知 → 跳过本轮（不记耗尽、不通知）；
        # 有读数但全超限 → 耗尽。
        if all(not traffic[m.instance_id]["readable"] for m in members):
            run.phase = "skipped"
            run.notes = "本轮无可用流量读数（全部成员当月无可用读数），不评估、不切换"
            run.ended_at = now_ts
            db.flush()
            return "skipped"
        return _trip_exhausted(
            db, owner, group, run,
            "组内无可用成员（全部超限 / 实例不存在 / 已释放）", datetime.now())
    lowest = min(usable, key=lambda m: (traffic[m.instance_id]["used_gb"], m.position))
    if not running:
        # 没人在跑：拉起流量最低的可用成员（首次建组 / 旧当班被保护停机后恢复）。
        run.target_instance_id = lowest.instance_id
        run.phase = "switching"
        db.flush()
        return _drive_switch(db, owner, group, run, members, providers, instances,
                             tenants, protections, now_ts)
    current = running[0]
    # 在跑成员的起跑时间：第一次看到它在跑时记下，本轮不切换（给 min_duty 一个起点）。
    if group.running_instance_id != current.instance_id or group.running_since is None:
        group.running_instance_id = current.instance_id
        group.running_since = now_ts
        run.phase = "evaluated"
        run.notes = "首次确认在跑成员，记录起跑时间，本轮不切换"
        run.ended_at = now_ts
        db.flush()
        return "evaluated"
    current_traffic = traffic[current.instance_id]
    if not current_traffic["readable"]:
        run.phase = "skipped"
        run.notes = "在跑成员当月无可用流量读数，无法比较，本轮不切换"
        run.ended_at = now_ts
        db.flush()
        return "skipped"
    if current_traffic["over_limit"]:
        # 在跑成员超限：保护 worker 会停它；均衡器有可用的低流量成员就换过去
        # （没在跑的健康成员不受 min_duty 限制），没有才耗尽。
        if lowest.instance_id == current.instance_id:
            return _trip_exhausted(
                db, owner, group, run,
                "在跑成员流量超限，且无其他可用成员", datetime.now())
        run.target_instance_id = lowest.instance_id
        run.phase = "switching"
        db.flush()
        return _drive_switch(db, owner, group, run, members, providers, instances,
                             tenants, protections, now_ts)
    if lowest.instance_id == current.instance_id:
        run.phase = "evaluated"
        run.notes = (f"在跑成员已是流量最低（{current_traffic['used_gb']:.2f} GB），"
                     f"无需切换")
        run.ended_at = now_ts
        db.flush()
        return "evaluated"
    diff = current_traffic["used_gb"] - traffic[lowest.instance_id]["used_gb"]
    running_secs = now_ts - (group.running_since or now_ts)
    if diff < group.diff_threshold_gb:
        run.phase = "evaluated"
        run.notes = (f"流量差 {diff:.2f} GB 未达阈值 {group.diff_threshold_gb:.2f} GB，"
                     f"无需切换")
        run.ended_at = now_ts
        db.flush()
        return "evaluated"
    if running_secs < group.min_duty_minutes * 60:
        run.phase = "evaluated"
        run.notes = (f"在跑成员仅运行 {running_secs // 60} 分钟，未满最短当班 "
                     f"{group.min_duty_minutes} 分钟，暂不切换")
        run.ended_at = now_ts
        db.flush()
        return "evaluated"
    run.target_instance_id = lowest.instance_id
    run.phase = "switching"
    db.flush()
    return _drive_switch(db, owner, group, run, members, providers, instances,
                         tenants, protections, now_ts)


def run_balance_for_all() -> dict:
    """全部均衡组一轮检查（同步函数，worker 经 to_thread 调用）。

    逐组走 _reconcile_group（评估 → 切换 → 结算同步 DDNS）。单组异常不掀翻整轮。
    返回本轮小结。
    """
    db = SessionLocal()
    try:
        groups = (
            db.query(models.BalanceGroup)
            .filter(models.BalanceGroup.enabled.is_(True))
            .order_by(models.BalanceGroup.id.asc())
            .all()
        )
        if not groups:
            return {"checked": 0}
        now_sh = datetime.now(_SHANGHAI)
        summary: dict = {"checked": 0, "evaluated": 0, "settled": 0,
                         "started": 0, "awaiting": 0, "exhausted": 0,
                         "skipped": 0, "failed": 0}
        for group in groups:
            summary["checked"] += 1
            try:
                result = _reconcile_group(db, group, now_sh)
            except Exception:  # noqa: BLE001 单组异常不掀翻整轮
                log.exception("CDT 均衡单组异常 group_id=%s", group.id)
                result = "failed"
            if result in summary:
                summary[result] += 1
            db.commit()
        return summary
    finally:
        db.close()


def evaluate_group_now(db: Session, group: models.BalanceGroup) -> str:
    """手动立即评估：越过整点边界强制评估一次。调用方负责 commit。"""
    return _reconcile_group(db, group, datetime.now(_SHANGHAI), force=True)


def manual_switch(db: Session, group: models.BalanceGroup,
                  member_id: int | None = None) -> dict:
    """手动切换：跳过差值阈值与 min_duty，立即切到指定成员（member_id）或
    用量最少的可用成员（不传）。其余走现有切换顺序（拉起目标等 Running →
    同步 DDNS → 按下班后设置处理其余成员 → 结算），完成通知走 balance 类别。

    拒绝情形抛 ManualSwitchError（带错误码），不静默：组停用/耗尽、正在切换、
    目标不存在或不属于该组、目标停用、目标已是当班、无可用成员、目标超限/
    读数未知/实例不存在。调用方负责 commit 与发起审计。
    返回 {action, target, note}，action 同 _drive_switch 的返回值。
    """
    if not group.enabled:
        raise ManualSwitchError("均衡组已停用，请先启用再手动切换")
    if group.exhausted:
        raise ManualSwitchError("均衡组已耗尽（熔断），请先重置耗尽再手动切换")
    open_run = _open_switch_run(db, group.id)
    if open_run is not None:
        raise ManualSwitchError(
            f"均衡组正在切换中（目标 {open_run.target_instance_id}），请等本轮切换完成后再手动切换")
    specified: models.BalanceMember | None = None
    if member_id is not None:
        specified = db.get(models.BalanceMember, member_id)
        if specified is None or specified.group_id != group.id:
            raise ManualSwitchError("目标成员不存在或不属于该均衡组", code=3004, status=404)
        if not specified.enabled:
            raise ManualSwitchError(
                f"目标成员 {specified.instance_name or specified.instance_id} 已停用"
                f"（退出轮换），请先启用再手动切换")
    members = active_members(db, group.id)
    if not members:
        raise ManualSwitchError("均衡组无启用成员，无法手动切换")
    now_sh = datetime.now(_SHANGHAI)
    now_ts = int(now_sh.timestamp())
    providers, instances, tenants = _load_context(db, group)
    protections = _load_protections(db, {m.tenant_id for m in members})
    traffic = {m.instance_id: _member_traffic(db, m, tenants.get(m.tenant_id), protections)
               for m in members}
    running = [(m, traffic[m.instance_id]) for m in members
               if (instances.get(m.tenant_id, {}).get(m.instance_id) is not None
                   and instances[m.tenant_id][m.instance_id].status == ProviderStatus.RUNNING)]
    duty = _pick_duty(group, running)
    if specified is not None:
        target = specified
        inst = instances.get(target.tenant_id, {}).get(target.instance_id)
        name = target.instance_name or target.instance_id
        if inst is None or inst.status == ProviderStatus.TERMINATED:
            raise ManualSwitchError(f"目标成员 {name} 的实例不存在（可能已释放），无法手动切换")
        t = traffic[target.instance_id]
        if not t["readable"]:
            raise ManualSwitchError(
                f"目标成员 {name} 当月无可用流量读数，无法确认未超限，暂不能手动切换")
        if t["over_limit"]:
            raise ManualSwitchError(f"目标成员 {name} 流量已超限，不能手动切换到该成员")
    else:
        picked = _pick_lowest_usable(db, members, tenants, protections, instances)
        if picked is None:
            if all(not traffic[m.instance_id]["readable"] for m in members):
                raise ManualSwitchError("无可用成员（全部成员当月无可用流量读数），无法手动切换")
            raise ManualSwitchError(
                "无可用成员（全部超限 / 实例不存在 / 已释放），无法手动切换")
        target = picked
    if duty is not None and target.instance_id == duty.instance_id:
        if specified is not None:
            raise ManualSwitchError(
                f"目标成员 {target.instance_name or target.instance_id} 已是当班，无需切换")
        raise ManualSwitchError(
            f"当班 {duty.instance_name or duty.instance_id} 已是用量最少的可用成员，无需切换")
    # 复用当前评估整点的 run 行（同手动立即评估），并记下已评估点：
    # 手动切换算本周期的一次干预，本周期不再自动评估。
    slot = eval_slot(now_sh, group.eval_period_hours)
    run = _get_run(db, group.id, slot)
    if run is None:
        run = models.BalanceRun(group_id=group.id, slot=slot)
        db.add(run)
    run.phase = "switching"
    run.running_instance_id = duty.instance_id if duty is not None else ""
    run.target_instance_id = target.instance_id
    run.start_attempts = 0
    run.started_at = now_ts
    run.ended_at = None
    run.notes = (f"手动切换到 {target.instance_name or target.instance_id}"
                 f"（跳过差值阈值与最短当班判定）")
    group.last_eval_slot = slot
    db.flush()
    owner = db.get(models.Tenant, group.tenant_id)
    action = _drive_switch(db, owner, group, run, members, providers, instances,
                           tenants, protections, now_ts,
                           lock_target=specified is not None)
    # 目标可能在推进中被换成其他候选（仅未指定目标时）：以 run 记录为准。
    actual = next((m for m in members if m.instance_id == run.target_instance_id), target)
    notes = {
        "settled": f"已切换到 {actual.instance_name or actual.instance_id} 并结算",
        "started": f"已下发开机 {actual.instance_name or actual.instance_id}，等它运行后自动停旧当班并结算",
        "awaiting": f"切换进行中，等待 {actual.instance_name or actual.instance_id} 运行",
        "start_failed": f"{actual.instance_name or actual.instance_id} 开机失败，下一轮自动重试",
        "stop_failed": run.notes or "停旧当班失败，下一轮重试",
        "error": run.notes or "手动切换已取消",
    }
    return {"action": action, "target": actual, "note": notes.get(action, action)}


# ---------------- 状态总览（给 GET 接口用） ----------------

def _iso(v):
    return v.isoformat() if v is not None else None


def _member_dict(member: models.BalanceMember, inst, traffic: dict,
                 running: bool) -> dict:
    return {
        "id": member.id,
        "group_id": member.group_id,
        "tenant_id": member.tenant_id,
        "instance_id": member.instance_id,
        "instance_name": member.instance_name or (inst.name if inst else member.instance_id),
        "region_id": member.region_id,
        "position": member.position,
        "enabled": bool(member.enabled),
        "off_duty_action": off_duty_action_of(member),
        "instance_status": inst.status.value if inst is not None else None,
        "public_ip": inst.public_ip if inst is not None else None,
        "used_gb": traffic["used_gb"] if traffic["readable"] else None,
        "used_source": traffic["source"],
        "used_readable": bool(traffic["readable"]),
        "quota_gb": traffic["quota"],
        "threshold_gb": traffic["threshold"],
        "over_limit": bool(traffic["over_limit"]),
        "is_running": running,
    }


def balance_groups_status(db: Session, tenant: models.Tenant) -> list[dict]:
    """均衡组状态总览：每组配成员实时状态 + 各成员流量 + 在跑成员 + 下次评估 + 阶段。"""
    groups = (
        db.query(models.BalanceGroup)
        .filter(models.BalanceGroup.tenant_id == tenant.id)
        .order_by(models.BalanceGroup.id.asc())
        .all()
    )
    now_sh = datetime.now(_SHANGHAI)
    out = []
    for group in groups:
        _providers, instances, tenants = _load_context(db, group)
        protections = _load_protections(
            db, {m.tenant_id for m in active_members(db, group.id)})
        all_members = (
            db.query(models.BalanceMember)
            .filter(models.BalanceMember.group_id == group.id)
            .order_by(models.BalanceMember.position.asc(), models.BalanceMember.id.asc())
            .all()
        )
        running_id, _tid, _reason = current_running_instance(db, group)
        open_run = _open_switch_run(db, group.id)
        last_run = (
            db.query(models.BalanceRun)
            .filter(models.BalanceRun.group_id == group.id)
            .order_by(models.BalanceRun.slot.desc())
            .first()
        )
        members_out = []
        for m in all_members:
            inst = instances.get(m.tenant_id, {}).get(m.instance_id)
            traffic = _member_traffic(db, m, tenants.get(m.tenant_id), protections)
            members_out.append(_member_dict(
                m, inst, traffic, running_id is not None and m.instance_id == running_id))
        out.append({
            "id": group.id,
            "tenant_id": group.tenant_id,
            "name": group.name,
            "eval_period_hours": group.eval_period_hours,
            "diff_threshold_gb": group.diff_threshold_gb,
            "min_duty_minutes": group.min_duty_minutes,
            "enabled": bool(group.enabled),
            "phase": group_phase(db, group),
            "exhausted": bool(group.exhausted),
            "exhausted_reason": group.exhausted_reason,
            "exhausted_at": _iso(group.exhausted_at),
            "last_eval_slot": group.last_eval_slot,
            "next_eval_at": next_eval_at(group, now_sh),
            "running_instance_id": running_id,
            "running_instance_name": next(
                (m.instance_name or m.instance_id for m in all_members
                 if m.instance_id == running_id), None),
            "running_since": group.running_since,
            "open_run_phase": open_run.phase if open_run else None,
            "open_run_slot": open_run.slot if open_run else None,
            "last_run_phase": last_run.phase if last_run else None,
            "last_run_notes": last_run.notes if last_run else None,
            "member_count": len(all_members),
            "members": members_out,
            "created_at": _iso(group.created_at),
            "updated_at": _iso(group.updated_at),
        })
    return out


def balance_runs(db: Session, group_id: int, limit: int = 50) -> list[dict]:
    """均衡历史：最近的评估记录（按评估边界倒序）。"""
    rows = (
        db.query(models.BalanceRun)
        .filter(models.BalanceRun.group_id == group_id)
        .order_by(models.BalanceRun.slot.desc())
        .limit(max(1, min(limit, 200)))
        .all()
    )
    return [{
        "group_id": r.group_id,
        "slot": r.slot,
        "running_instance_id": r.running_instance_id,
        "target_instance_id": r.target_instance_id,
        "phase": r.phase,
        "start_attempts": r.start_attempts,
        "started_at": r.started_at,
        "ended_at": r.ended_at,
        "notes": r.notes,
    } for r in rows]
