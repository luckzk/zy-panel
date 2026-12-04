"""CDT 单机保活 worker：每轮为每个阿里云租户做一次保活检查。

停机即拉起（经 cdt_keepalive_service），单租户失败不影响其他租户；
保活逻辑本身见 services/cdt_keepalive_service.py。
"""
import asyncio
import logging

from ..db import models
from ..db.session import SessionLocal
from ..services.cdt_keepalive_service import run_keepalive_for_tenant

log = logging.getLogger(__name__)


async def poll_cdt_keepalive() -> None:
    """定时入口：为全部阿里云租户跑一次单机保活检查。"""
    db = SessionLocal()
    try:
        tenant_ids = [t.id for t in db.query(models.Tenant).filter(models.Tenant.provider == "aliyun").all()]
    finally:
        db.close()
    for tenant_id in tenant_ids:
        try:
            summary = await asyncio.to_thread(run_keepalive_for_tenant, tenant_id)
            if summary.get("started") or summary.get("recovered") or summary.get("failed"):
                log.info("CDT 保活轮询 tenant_id=%s: %s", tenant_id, summary)
        except Exception:
            log.exception("CDT 单机保活异常 tenant_id=%s", tenant_id)
        await asyncio.sleep(1.0)
