"""CDT 流量均衡 worker：主轮询每 60 秒为全部均衡组做一次评估检查（未到评估
整点时零云 API 调用）；加速轮每 10 秒只在有进行中切换时跑，切换交接尽快收尾。

均衡逻辑本身见 services/cdt_balance_service.py；单组失败不影响其他组。
"""
import asyncio
import logging

from ..db.session import SessionLocal
from ..services.cdt_balance_service import has_open_switch, run_balance_for_all

log = logging.getLogger(__name__)


async def poll_cdt_balance() -> None:
    """定时入口：为全部均衡组跑一次评估检查。"""
    try:
        summary = await asyncio.to_thread(run_balance_for_all)
        if summary.get("settled") or summary.get("exhausted") or summary.get("failed"):
            log.info("CDT 均衡轮询: %s", summary)
    except Exception:
        log.exception("CDT 流量均衡异常")


async def poll_cdt_balance_accel() -> None:
    """加速入口：只在有进行中切换时跑一轮（切换交接 10 秒一轮推进）。

    没有进行中切换时直接返回，不打任何云 API。
    """
    db = SessionLocal()
    try:
        open_switch = has_open_switch(db)
    finally:
        db.close()
    if not open_switch:
        return
    try:
        await asyncio.to_thread(run_balance_for_all)
    except Exception:
        log.exception("CDT 流量均衡加速轮异常")
