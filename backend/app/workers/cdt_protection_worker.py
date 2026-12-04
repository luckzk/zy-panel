"""CDT 流量保护 worker：每轮为每个阿里云租户做一次超限检查。

只读判定 + 超限时才下发停机（经 cdt_protection_service），单租户失败不影响
其他租户；保护逻辑本身见 services/cdt_protection_service.py。
"""
import asyncio
import logging

from ..db import models
from ..db.session import SessionLocal
from ..services.cdt_protection_service import run_protection_for_tenant

log = logging.getLogger(__name__)


async def poll_cdt_protection() -> None:
    """定时入口：为全部阿里云租户跑一次流量保护检查。"""
    db = SessionLocal()
    try:
        tenant_ids = [t.id for t in db.query(models.Tenant).filter(models.Tenant.provider == "aliyun").all()]
    finally:
        db.close()
    for tenant_id in tenant_ids:
        try:
            summary = await asyncio.to_thread(run_protection_for_tenant, tenant_id)
            if summary.get("stopped") or summary.get("recovered") or summary.get("failed"):
                log.info("CDT 保护轮询 tenant_id=%s: %s", tenant_id, summary)
        except Exception:
            log.exception("CDT 流量保护异常 tenant_id=%s", tenant_id)
        await asyncio.sleep(1.0)
