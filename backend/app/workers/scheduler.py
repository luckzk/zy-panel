"""APScheduler 调度器：后台定时任务统一入口。"""
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .ip_worker import run_ip_tasks
from .scheduled_worker import run_scheduled_tasks
from .snatch_worker import poll_snatch_tasks
from .aliyun_spot_worker import poll_spot_tasks
from .cdt_worker import poll_cdt_traffic
from .cdt_protection_worker import poll_cdt_protection
from .cdt_keepalive_worker import poll_cdt_keepalive
from .cdt_dns_worker import poll_cdt_dns
from .cdt_shift_worker import poll_cdt_shift, poll_cdt_shift_accel
from .cdt_balance_worker import poll_cdt_balance, poll_cdt_balance_accel
from ..services.report_service import check_and_send_daily_report

log = logging.getLogger(__name__)

SNATCH_POLL_INTERVAL_SEC = 15  # 全局扫描节拍；各任务的实际间隔由任务自身 interval_sec 控制
IP_CHANGE_POLL_INTERVAL_SEC = 30  # 换 IP 任务轮询间隔
SCHEDULED_TASK_INTERVAL_SEC = 60  # 定时任务（cron）扫描间隔
DAILY_REPORT_CHECK_INTERVAL_SEC = 300  # 每日报告到点检查间隔（具体发送时间由 daily_report_time 配置决定）
CDT_TRAFFIC_INTERVAL_SEC = 300  # CDT 流量采样间隔
CDT_PROTECTION_INTERVAL_SEC = 300  # CDT 流量保护检查间隔（与采样同频，判定用最新采样）
CDT_KEEPALIVE_INTERVAL_SEC = 60  # CDT 单机保活检查间隔（停了要尽快拉起）
CDT_DNS_INTERVAL_SEC = 60  # CDT DDNS 对账间隔（稳定态零请求，放 60 秒不心疼）
CDT_SHIFT_INTERVAL_SEC = 60  # CDT 联合换班主轮询间隔（排班点到了就交接）
CDT_SHIFT_ACCEL_INTERVAL_SEC = 10  # CDT 联合换班加速轮间隔（只在有进行中换班时跑）
CDT_BALANCE_INTERVAL_SEC = 60  # CDT 流量均衡主轮询间隔（未到评估整点时零云 API 调用）
CDT_BALANCE_ACCEL_INTERVAL_SEC = 10  # CDT 流量均衡加速轮间隔（只在有进行中切换时跑）

scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")


def start_scheduler() -> None:
    """注册定时任务并启动（应用 lifespan 中调用）。"""
    scheduler.add_job(
        poll_snatch_tasks,
        "interval",
        seconds=SNATCH_POLL_INTERVAL_SEC,
        id="snatch-poll",
        replace_existing=True,
        max_instances=1,  # 防止上次未跑完又触发
    )
    scheduler.add_job(
        poll_spot_tasks,
        "interval",
        seconds=SNATCH_POLL_INTERVAL_SEC,  # 复用抢机扫描节拍；各任务实际间隔由自身 interval_sec 控制
        id="aliyun-spot-poll",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        run_ip_tasks,
        "interval",
        seconds=IP_CHANGE_POLL_INTERVAL_SEC,
        id="ip-change-poll",
        replace_existing=True,
        max_instances=1,  # 防止上次未跑完又触发
    )
    scheduler.add_job(
        run_scheduled_tasks,
        "interval",
        seconds=SCHEDULED_TASK_INTERVAL_SEC,
        id="scheduled-tasks",
        replace_existing=True,
        max_instances=1,  # 防止上次未跑完又触发
    )
    scheduler.add_job(
        check_and_send_daily_report,
        "interval",
        seconds=DAILY_REPORT_CHECK_INTERVAL_SEC,
        id="daily-report",
        replace_existing=True,
        max_instances=1,  # 巡检聚合可能较慢，防止重叠
    )
    scheduler.add_job(
        poll_cdt_traffic,
        "interval",
        seconds=CDT_TRAFFIC_INTERVAL_SEC,
        id="cdt-traffic-poll",
        replace_existing=True,
        max_instances=1,  # CDT 接口按账号计费周期采样，防止重叠
    )
    scheduler.add_job(
        poll_cdt_protection,
        "interval",
        seconds=CDT_PROTECTION_INTERVAL_SEC,
        id="cdt-protection-poll",
        replace_existing=True,
        max_instances=1,  # 超限停机不可重叠执行
    )
    scheduler.add_job(
        poll_cdt_keepalive,
        "interval",
        seconds=CDT_KEEPALIVE_INTERVAL_SEC,
        id="cdt-keepalive-poll",
        replace_existing=True,
        max_instances=1,  # 拉起指令不可重叠执行
    )
    scheduler.add_job(
        poll_cdt_dns,
        "interval",
        seconds=CDT_DNS_INTERVAL_SEC,
        id="cdt-dns-poll",
        replace_existing=True,
        max_instances=1,  # 对账不可重叠执行
    )
    scheduler.add_job(
        poll_cdt_shift,
        "interval",
        seconds=CDT_SHIFT_INTERVAL_SEC,
        id="cdt-shift-poll",
        replace_existing=True,
        max_instances=1,  # 换班交接不可重叠执行
    )
    scheduler.add_job(
        poll_cdt_shift_accel,
        "interval",
        seconds=CDT_SHIFT_ACCEL_INTERVAL_SEC,
        id="cdt-shift-accel",
        replace_existing=True,
        max_instances=1,  # 加速轮只推进进行中换班，无换班时直接返回
    )
    scheduler.add_job(
        poll_cdt_balance,
        "interval",
        seconds=CDT_BALANCE_INTERVAL_SEC,
        id="cdt-balance-poll",
        replace_existing=True,
        max_instances=1,  # 均衡评估与切换不可重叠执行
    )
    scheduler.add_job(
        poll_cdt_balance_accel,
        "interval",
        seconds=CDT_BALANCE_ACCEL_INTERVAL_SEC,
        id="cdt-balance-accel",
        replace_existing=True,
        max_instances=1,  # 加速轮只推进进行中切换，无切换时直接返回
    )
    scheduler.start()
    log.info(
        "APScheduler 已启动，抢机轮询间隔 %ss，换 IP 轮询间隔 %ss，定时任务扫描间隔 %ss，每日报告检查间隔 %ss，CDT 流量采样间隔 %ss，CDT 流量保护检查间隔 %ss，CDT 单机保活检查间隔 %ss，CDT DDNS 对账间隔 %ss，CDT 联合换班主轮询间隔 %ss，CDT 联合换班加速轮间隔 %ss，CDT 流量均衡主轮询间隔 %ss，CDT 流量均衡加速轮间隔 %ss",
        SNATCH_POLL_INTERVAL_SEC,
        IP_CHANGE_POLL_INTERVAL_SEC,
        SCHEDULED_TASK_INTERVAL_SEC,
        DAILY_REPORT_CHECK_INTERVAL_SEC,
        CDT_TRAFFIC_INTERVAL_SEC,
        CDT_PROTECTION_INTERVAL_SEC,
        CDT_KEEPALIVE_INTERVAL_SEC,
        CDT_DNS_INTERVAL_SEC,
        CDT_SHIFT_INTERVAL_SEC,
        CDT_SHIFT_ACCEL_INTERVAL_SEC,
        CDT_BALANCE_INTERVAL_SEC,
        CDT_BALANCE_ACCEL_INTERVAL_SEC,
    )


def shutdown_scheduler() -> None:
    scheduler.shutdown(wait=False)
