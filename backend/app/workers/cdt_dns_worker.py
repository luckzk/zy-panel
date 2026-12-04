"""CDT DDNS 对账 worker：每轮为全部已绑定 DNS 记录做一次对账。

稳定态零 Cloudflare 请求；失败冷却 120 秒；单条异常不掀翻整轮。
对账逻辑见 services/cdt_dns_service.py。
"""
import asyncio
import logging

from ..services.cdt_dns_service import reconcile_all_dns

log = logging.getLogger(__name__)


async def poll_cdt_dns() -> None:
    """定时入口：全部已绑定 DNS 记录一轮对账。"""
    try:
        summary = await asyncio.to_thread(reconcile_all_dns)
    except Exception:
        log.exception("CDT DDNS 对账异常")
        return
    if summary.get("checked") and (summary.get("synced") or summary.get("failed")):
        log.info("CDT DDNS 对账: %s", summary)
