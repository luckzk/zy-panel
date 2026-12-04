"""CDT 流量定时采样 worker：每轮为每个阿里云租户拉一次当月累计流量并落库。

两个流量包（中国内地 20GB / 非中国内地 200GB）各记一行——一次接口调用
返回全部地域明细，按池分别求和；只采租户存的地域那一池，另一个池的卡片
会永远显示“暂无采样数据”。只读查询，不做任何写操作。单租户失败只记
不可用样本（used_gb 为空 + error），不影响其他租户；采样失败绝不把
用量写成 0。
"""
import asyncio
import logging
from datetime import datetime

from ..db import models
from ..db.session import SessionLocal
from ..providers import get_provider
from ..providers.aliyun import (CDT_POOL_CHINA, CDT_POOL_INTERNATIONAL,
                                CDT_POOL_LABELS, CDT_POOL_QUOTAS)
from ..providers.base import ProviderError

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now()


async def _sample_one(tenant_id: int) -> None:
    db = SessionLocal()
    try:
        tenant = db.get(models.Tenant, tenant_id)
        if tenant is None:
            return
        try:
            provider = get_provider(tenant)
        except ProviderError as exc:
            # 凭证缺失/解密失败：两池各记一条不可用样本
            results = [{
                "pool": pool, "pool_label": CDT_POOL_LABELS[pool],
                "used_gb": None, "quota_gb": CDT_POOL_QUOTAS[pool],
                "available": False, "error": exc.message, "error_kind": "config",
            } for pool in (CDT_POOL_CHINA, CDT_POOL_INTERNATIONAL)]
        else:
            results = await asyncio.to_thread(provider.get_cdt_traffic_all)
        for result in results:
            db.add(models.CdtTrafficSample(
                tenant_id=tenant_id,
                pool=result["pool"],
                used_gb=result.get("used_gb"),
                quota_gb=result["quota_gb"],
                available=bool(result.get("available")),
                error=(result.get("error") or "")[:300] or None,
                error_kind=result.get("error_kind"),
                sampled_at=_now(),
            ))
        db.commit()
        for result in results:
            if result.get("available"):
                log.info("CDT 采样 tenant_id=%s pool=%s used=%.4fGB/quota=%.0fGB",
                         tenant_id, result["pool"], result["used_gb"], result["quota_gb"])
            else:
                log.warning("CDT 采样不可用 tenant_id=%s pool=%s: %s",
                            tenant_id, result["pool"], result.get("error"))
    finally:
        db.close()


async def poll_cdt_traffic() -> None:
    """定时入口：为全部阿里云租户采样一次 CDT 流量。"""
    db = SessionLocal()
    try:
        tenant_ids = [t.id for t in db.query(models.Tenant).filter(models.Tenant.provider == "aliyun").all()]
    finally:
        db.close()
    for tenant_id in tenant_ids:
        try:
            await _sample_one(tenant_id)
        except Exception:
            log.exception("CDT 流量采样异常 tenant_id=%s", tenant_id)
        await asyncio.sleep(1.0)
