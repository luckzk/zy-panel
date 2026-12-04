"""CDT 联合换班 worker：主轮询每 60 秒为每个阿里云租户做一次换班检查；
加速轮每 10 秒只在有进行中换班时跑，换班交接尽快收尾。

换班逻辑本身见 services/cdt_shift_service.py；单租户失败不影响其他租户。
"""
import asyncio
import logging

from ..db import models
from ..db.session import SessionLocal
from ..services.cdt_shift_service import run_shift_for_tenant, tenants_with_open_runs

log = logging.getLogger(__name__)


async def poll_cdt_shift() -> None:
    """定时入口：为全部阿里云租户跑一次联合换班检查。"""
    db = SessionLocal()
    try:
        tenant_ids = [t.id for t in db.query(models.Tenant).filter(models.Tenant.provider == "aliyun").all()]
    finally:
        db.close()
    for tenant_id in tenant_ids:
        try:
            summary = await asyncio.to_thread(run_shift_for_tenant, tenant_id)
            if summary.get("settled") or summary.get("breaker") or summary.get("failed"):
                log.info("CDT 换班轮询 tenant_id=%s: %s", tenant_id, summary)
        except Exception:
            log.exception("CDT 联合换班异常 tenant_id=%s", tenant_id)
        await asyncio.sleep(1.0)


async def poll_cdt_shift_accel() -> None:
    """加速入口：只对有进行中换班的租户跑一轮（换班交接 10 秒一轮推进）。

    没有进行中换班时直接返回，不打任何云 API。
    """
    db = SessionLocal()
    try:
        tenant_ids = tenants_with_open_runs(db)
    finally:
        db.close()
    for tenant_id in tenant_ids:
        try:
            await asyncio.to_thread(run_shift_for_tenant, tenant_id)
        except Exception:
            log.exception("CDT 联合换班加速轮异常 tenant_id=%s", tenant_id)
        await asyncio.sleep(0.5)
