"""阿里云厂商命名空间路由：磁盘/快照/EIP/监控（归一化之外的厂商能力）。"""
import logging
import threading
import time
import uuid

from fastapi import APIRouter, Depends, File, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..core.deps import get_current_user, get_db
from ..core.response import err, ok
from ..db import models
from ..providers import get_provider
from ..providers.aliyun import (
    IMAGE_IMPORT_ARCHITECTURES,
    IMAGE_IMPORT_FORMATS,
    IMAGE_IMPORT_OS_TYPES,
    IMAGE_IMPORT_PLATFORMS,
)
from ..providers.base import ProviderError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/aliyun", tags=["阿里云"])


def _get_aliyun(db: Session, tenant_id: int):
    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return None, err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return None, err(2002, "该租户不是阿里云账号", status=400)
    try:
        return get_provider(tenant), None
    except ProviderError as exc:
        return None, err(exc.code, exc.message, status=exc.http_status)


def _handle(exc: ProviderError):
    return err(exc.code, exc.message, status=exc.http_status)


# ---------------- 磁盘 ----------------
@router.get("/disks", summary="云盘列表")
def list_disks(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok([v.to_dict() for v in p.list_volumes()])
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云云盘列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class ResizeIn(BaseModel):
    tenant_id: int
    new_size_gb: int


@router.post("/disks/{disk_id}/resize", summary="云盘扩容（只允许调大）")
def resize_disk(
    disk_id: str, body: ResizeIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    if body.new_size_gb <= 0:
        return err(2002, "new_size_gb 必须大于 0", status=400)
    try:
        p.resize_disk(disk_id, body.new_size_gb)
        write_log(db, user.id, "aliyun.disk_resize", f"云盘 {disk_id} 扩容到 {body.new_size_gb}GB")
        return ok({"disk_id": disk_id, "new_size_gb": body.new_size_gb})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云云盘扩容异常")
        return err(3100, f"扩容失败：{str(exc)[:200]}", status=500)


# ---------------- 快照 ----------------
@router.get("/snapshots", summary="快照列表")
def list_snapshots(
    tenant_id: int = Query(description="租户 ID（必填）"),
    disk_id: str | None = Query(default=None, description="按云盘过滤"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_snapshots(disk_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云快照列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class SnapshotCreateIn(BaseModel):
    tenant_id: int
    disk_id: str
    name: str = ""


@router.post("/snapshots", summary="创建快照")
def create_snapshot(
    body: SnapshotCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_snapshot(body.disk_id, body.name)
        write_log(db, user.id, "aliyun.snapshot_create", f"云盘 {body.disk_id} 创建快照 {r.get('snapshot_id')}")
        return ok(r)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建快照异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)


@router.delete("/snapshots/{snapshot_id}", summary="删除快照")
def delete_snapshot(
    snapshot_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_snapshot(snapshot_id)
        write_log(db, user.id, "aliyun.snapshot_delete", f"删除快照 {snapshot_id}")
        return ok({"snapshot_id": snapshot_id})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除快照异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)


# ---------------- EIP ----------------
@router.get("/eips", summary="弹性公网 IP 列表")
def list_eips(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_eips())
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 EIP 列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class EipAllocateIn(BaseModel):
    tenant_id: int
    bandwidth: int = 5


@router.post("/eips", summary="申请 EIP（按量付费，按流量计费）")
def allocate_eip(
    body: EipAllocateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    if not 1 <= body.bandwidth <= 500:
        return err(2002, "带宽范围 1-500 Mbps", status=400)
    try:
        r = p.allocate_eip(body.bandwidth)
        write_log(db, user.id, "aliyun.eip_allocate", f"申请 EIP {r.get('ip')}（{body.bandwidth}Mbps）")
        return ok(r)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云申请 EIP 异常")
        return err(3100, f"申请失败：{str(exc)[:200]}", status=500)


class EipBindIn(BaseModel):
    tenant_id: int
    allocation_id: str
    instance_id: str


@router.post("/eips/bind", summary="EIP 绑定实例")
def bind_eip(
    body: EipBindIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        p.associate_eip(body.allocation_id, body.instance_id)
        write_log(db, user.id, "aliyun.eip_bind", f"EIP {body.allocation_id} 绑定实例 {body.instance_id}")
        return ok({"allocation_id": body.allocation_id, "instance_id": body.instance_id})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 EIP 绑定异常")
        return err(3100, f"绑定失败：{str(exc)[:200]}", status=500)


@router.post("/eips/unbind", summary="EIP 解绑实例")
def unbind_eip(
    body: EipBindIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        p.unassociate_eip(body.allocation_id, body.instance_id)
        write_log(db, user.id, "aliyun.eip_unbind", f"EIP {body.allocation_id} 解绑实例 {body.instance_id}")
        return ok({"allocation_id": body.allocation_id})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 EIP 解绑异常")
        return err(3100, f"解绑失败：{str(exc)[:200]}", status=500)


@router.delete("/eips/{allocation_id}", summary="释放 EIP")
def release_eip(
    allocation_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.release_eip(allocation_id)
        write_log(db, user.id, "aliyun.eip_release", f"释放 EIP {allocation_id}")
        return ok({"allocation_id": allocation_id})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云释放 EIP 异常")
        return err(3100, f"释放失败：{str(exc)[:200]}", status=500)


# ---------------- 监控 ----------------
@router.get("/instances/{instance_id}/metrics", summary="实例监控指标（CMS）")
def instance_metrics(
    instance_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    hours: int = Query(default=6, ge=1, le=72, description="回看小时数"),
    region_id: str | None = Query(default=None, description="阿里云地域 ID（不传则用租户默认地域）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok({"instance_id": instance_id, "charts": p.get_instance_metrics(instance_id, hours, region_id=region_id)})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云监控指标异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


# ---------------- 镜像 ----------------
@router.get("/images", summary="自定义镜像列表")
def list_images(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_images(region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云镜像列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.get("/images/public", summary="公共镜像列表（创建实例/抢占式任务用）")
def list_public_images(
    tenant_id: int = Query(description="租户 ID（必填）"),
    os_type: str = Query(default="linux", description="linux / windows"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_public_images(os_type, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云公共镜像异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class ImageCreateIn(BaseModel):
    tenant_id: int
    instance_id: str | None = None
    snapshot_id: str | None = None
    name: str = ""
    description: str = ""
    region_id: str | None = None  # 镜像所在地域，不填用租户默认


@router.post("/images", summary="创建自定义镜像（从实例或快照）")
def create_image(
    body: ImageCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_image(body.instance_id, body.snapshot_id, body.name, body.description,
                           region_id=body.region_id)
        write_log(db, user.id, "aliyun.image_create", f"创建镜像 {r.get('image_id')}（{body.name}）")
        return ok(r)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建镜像异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)


class ImageImportIn(BaseModel):
    tenant_id: int
    region_id: str | None = None  # 导入地域，须与 OSS Bucket 同地域；不填用租户默认
    image_name: str = ""
    oss_bucket: str = ""
    oss_object: str = ""
    format: str = "QCOW2"  # RAW / VHD / QCOW2 / VMDK
    platform: str = "Others Linux"
    architecture: str = "x86_64"  # i386 / x86_64 / arm64
    os_type: str = "linux"  # linux / windows
    disk_image_size: int | None = None  # GiB，1~2048，不填由阿里云按镜像文件定
    role_name: str | None = None  # 不填默认 AliyunECSImageImportDefaultRole


@router.post("/images/import", summary="导入镜像（ImportImage，从同地域 OSS 镜像文件）")
def import_image(
    body: ImageImportIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # 必填校验先于租户查询：缺参直接报清，不打阿里云
    for field, label in (("image_name", "镜像名"), ("oss_bucket", "OSS Bucket"),
                         ("oss_object", "OSS 对象 key")):
        if not (getattr(body, field) or "").strip():
            return err(3002, f"{label}（{field}）不能为空", status=400)
    # 枚举校验同样先行（与 provider 组装层同一套常量，防两处漂移）
    if (body.format or "").strip().upper() not in IMAGE_IMPORT_FORMATS:
        return err(3002, f"镜像格式须为 {'/'.join(IMAGE_IMPORT_FORMATS)} 之一，收到：{body.format!r}", status=400)
    if (body.architecture or "").strip() not in IMAGE_IMPORT_ARCHITECTURES:
        return err(3002, f"架构须为 {'/'.join(IMAGE_IMPORT_ARCHITECTURES)} 之一，收到：{body.architecture!r}", status=400)
    if (body.os_type or "").strip().lower() not in IMAGE_IMPORT_OS_TYPES:
        return err(3002, f"系统类型须为 linux 或 windows，收到：{body.os_type!r}", status=400)
    if (body.platform or "").strip() not in IMAGE_IMPORT_PLATFORMS:
        return err(3002, f"平台不在阿里云支持列表内：{body.platform!r}", status=400)
    if body.disk_image_size is not None and not (1 <= body.disk_image_size <= 2048):
        return err(3002, "磁盘大小（GiB）须在 1~2048 之间", status=400)
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.import_image(
            image_name=body.image_name.strip(),
            oss_bucket=body.oss_bucket.strip(),
            oss_object=body.oss_object.strip(),
            image_format=body.format,
            platform=body.platform,
            architecture=body.architecture,
            os_type=body.os_type,
            disk_image_size=body.disk_image_size,
            role_name=body.role_name,
            region_id=body.region_id,
        )
    except ProviderError as exc:
        # 含格式/架构等枚举校验（3002）与阿里云原样错误（含角色未授权引导）
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云导入镜像异常")
        return err(3100, f"导入失败：{str(exc)[:300]}", status=500)
    write_log(db, user.id, "aliyun.image_import",
              f"导入镜像 {r.get('image_id')}（{body.image_name.strip()}，"
              f"来源 {body.oss_bucket.strip()}/{body.oss_object.strip()}，任务 {r.get('task_id')}）")
    return ok(r)


@router.delete("/images/{image_id}", summary="删除自定义镜像")
def delete_image(
    image_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_image(image_id, region_id)
        write_log(db, user.id, "aliyun.image_delete", f"删除镜像 {image_id}")
        return ok({"image_id": image_id})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除镜像异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)


# ---------------- 费用 ----------------
@router.get("/billing/summary", summary="费用概览（余额 + 当月账单）")
def billing_summary(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        balance = p.get_account_balance()
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云余额查询异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)
    try:
        bill = p.get_month_bill()
    except Exception as exc:
        log.warning("阿里云账单查询失败: %s", exc)
        bill = {"billing_cycle": "", "total": 0, "products": [], "error": str(exc)[:150]}
    return ok({"balance": balance, "bill": bill})


@router.get("/overview", summary="租户总览（余额 + 当月账单 + 默认地域资源数，只读）")
def aliyun_overview(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        balance = p.get_account_balance()
    except Exception as exc:
        log.warning("阿里云余额查询失败: %s", exc)
        balance = None
    try:
        bill = p.get_month_bill()
    except Exception as exc:
        log.warning("阿里云账单查询失败: %s", exc)
        bill = None

    def _count(fn, label: str):
        try:
            return len(fn())
        except Exception as exc:
            log.warning("阿里云%s查询失败: %s", label, exc)
            return None

    resources = {
        "instances": _count(lambda: p.list_instances(), "实例"),
        "rds": _count(lambda: p.list_db_instances(), "RDS"),
        "vpcs": _count(lambda: p.list_vpcs(), "VPC"),
        "buckets": _count(lambda: p.list_buckets(), "OSS"),
    }
    return ok({"region": tenant.region or "", "balance": balance, "bill": bill, "resources": resources})


# ---------------- 抢占式任务支持数据 ----------------
@router.get("/instance-types", summary="实例规格列表")
def list_instance_types(
    tenant_id: int = Query(description="租户 ID（必填）"),
    zone_id: str = Query(default="", description="可用区过滤"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_instance_types(zone_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云规格列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.get("/vswitches", summary="交换机列表")
def list_vswitches(
    tenant_id: int = Query(description="租户 ID（必填）"),
    zone_id: str = Query(default="", description="可用区过滤"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_vswitches(zone_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云交换机列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


# ---------------- 抢占式实例任务 ----------------
def _spot_to_out(t) -> dict:
    import json as _json
    try:
        logs = _json.loads(t.recent_logs) if t.recent_logs else []
    except Exception:
        logs = []
    return {
        "id": t.id, "tenant_id": t.tenant_id, "name": t.name,
        "region_id": t.region_id, "zone_id": t.zone_id,
        "instance_type": t.instance_type, "image_id": t.image_id,
        "vswitch_id": t.vswitch_id, "security_group_id": t.security_group_id,
        "spot_strategy": t.spot_strategy, "spot_price_limit": t.spot_price_limit,
        "system_disk_category": t.system_disk_category, "system_disk_size": t.system_disk_size,
        "bandwidth_out": t.bandwidth_out, "instance_name": t.instance_name,
        "status": t.status, "interval_sec": t.interval_sec, "max_attempts": t.max_attempts,
        "attempts": t.attempts, "last_error": t.last_error,
        "recent_logs": logs,
        "last_attempt_at": t.last_attempt_at.isoformat() if t.last_attempt_at else None,
        "next_attempt_at": t.next_attempt_at.isoformat() if t.next_attempt_at else None,
        "created_instance_id": t.created_instance_id,
    }


class SpotTaskIn(BaseModel):
    tenant_id: int
    name: str
    region_id: str
    zone_id: str = ""
    instance_type: str
    image_id: str
    vswitch_id: str
    security_group_id: str
    spot_strategy: str = "SpotWithPriceLimit"
    spot_price_limit: str | None = None
    system_disk_category: str = "cloud_essd"
    system_disk_size: int = 40
    bandwidth_out: int = 5
    instance_name: str = "panel-spot"
    interval_sec: int = 60
    max_attempts: int = 0


@router.get("/spot-tasks", summary="抢占式任务列表")
def list_spot_tasks(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域过滤，不填列全部"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    q = db.query(models.AliyunSpotTask).filter(
        models.AliyunSpotTask.tenant_id == tenant_id
    )
    if region_id:
        q = q.filter(models.AliyunSpotTask.region_id == region_id)
    tasks = q.order_by(models.AliyunSpotTask.id.desc()).all()
    return ok([_spot_to_out(t) for t in tasks])


@router.post("/spot-tasks", summary="创建抢占式任务")
def create_spot_task(
    body: SpotTaskIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    if body.spot_strategy not in ("SpotWithPriceLimit", "SpotAsPriceGo"):
        return err(2002, "spot_strategy 仅支持 SpotWithPriceLimit / SpotAsPriceGo", status=400)
    if body.spot_strategy == "SpotWithPriceLimit" and not body.spot_price_limit:
        return err(2002, "限价策略必须填写最高出价 spot_price_limit", status=400)
    t = models.AliyunSpotTask(**{k: v for k, v in body.model_dump().items()})
    db.add(t)
    db.commit()
    db.refresh(t)
    write_log(db, user.id, "aliyun.spot_create", f"创建抢占式任务 {t.name}")
    return ok(_spot_to_out(t))


@router.post("/spot-tasks/{task_id}/start", summary="启动抢占式任务")
def start_spot_task(
    task_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    t = db.get(models.AliyunSpotTask, task_id)
    if t is None:
        return err(2001, "任务不存在", status=404)
    p, e = _get_aliyun(db, t.tenant_id)
    if e:
        return e
    if t.status == "running":
        return err(2002, "任务已在运行中", status=400)
    t.status = "running"
    t.next_attempt_at = None
    db.commit()
    write_log(db, user.id, "aliyun.spot_start", f"启动抢占式任务 {t.name}")
    return ok(_spot_to_out(t))


@router.post("/spot-tasks/{task_id}/pause", summary="暂停抢占式任务")
def pause_spot_task(
    task_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    t = db.get(models.AliyunSpotTask, task_id)
    if t is None:
        return err(2001, "任务不存在", status=404)
    if t.status != "running":
        return err(2002, "只有运行中的任务可以暂停", status=400)
    t.status = "paused"
    db.commit()
    write_log(db, user.id, "aliyun.spot_pause", f"暂停抢占式任务 {t.name}")
    return ok(_spot_to_out(t))


@router.delete("/spot-tasks/{task_id}", summary="删除抢占式任务")
def delete_spot_task(
    task_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    t = db.get(models.AliyunSpotTask, task_id)
    if t is None:
        return err(2001, "任务不存在", status=404)
    if t.status == "running":
        return err(2002, "请先暂停运行中的任务再删除", status=400)
    db.delete(t)
    db.commit()
    write_log(db, user.id, "aliyun.spot_delete", f"删除抢占式任务 {t.name}")
    return ok({"id": task_id})


# ---------------- RAM 子用户 ----------------
@router.get("/ram/users", summary="RAM 用户列表")
def list_ram_users(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_ram_users())
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 RAM 用户列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class RamUserIn(BaseModel):
    tenant_id: int
    user_name: str
    display_name: str = ""
    mobile_phone: str = ""
    email: str = ""
    comments: str = ""


@router.post("/ram/users", summary="创建 RAM 用户")
def create_ram_user(
    body: RamUserIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_ram_user(body.user_name, body.display_name,
                              body.mobile_phone, body.email, body.comments)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建 RAM 用户异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.ram_user_create", f"创建 RAM 用户 {r['user_name']}")
    return ok(r)


@router.delete("/ram/users/{user_name}", summary="删除 RAM 用户（含其 AccessKey）")
def delete_ram_user(
    user_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_ram_user(user_name)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除 RAM 用户异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.ram_user_delete", f"删除 RAM 用户 {user_name}")
    return ok({"user_name": user_name})


@router.get("/ram/users/{user_name}/keys", summary="RAM 用户 AccessKey 列表")
def list_ram_access_keys(
    user_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_access_keys(user_name))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 AccessKey 列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class RamKeyIn(BaseModel):
    tenant_id: int


@router.post("/ram/users/{user_name}/keys", summary="为 RAM 用户创建 AccessKey（Secret 仅返回一次）")
def create_ram_access_key(
    user_name: str,
    body: RamKeyIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_access_key(user_name)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建 AccessKey 异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.ram_key_create", f"为 RAM 用户 {user_name} 创建 AccessKey")
    return ok(r)


@router.delete("/ram/users/{user_name}/keys/{key_id}", summary="删除 RAM 用户 AccessKey")
def delete_ram_access_key(
    user_name: str,
    key_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_access_key(user_name, key_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除 AccessKey 异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.ram_key_delete", f"删除 RAM 用户 {user_name} 的 AccessKey {key_id}")
    return ok({"user_name": user_name, "key_id": key_id})


# ---------------- 安全组 ----------------
@router.get("/security-groups", summary="安全组列表")
def list_security_groups(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok([g.to_dict() for g in p.list_security_groups(region_id)])
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云安全组列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.get("/security-groups/{sg_id}/rules", summary="安全组规则列表")
def list_security_group_rules(
    sg_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_security_group_rules(sg_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云安全组规则列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class SgRuleIn(BaseModel):
    tenant_id: int
    direction: str = "ingress"  # ingress / egress
    protocol: str = "tcp"       # tcp / udp / icmp / all
    port_range: str = ""        # 如 80/80、8000/9000、-1/-1（全部）
    cidr: str = "0.0.0.0/0"
    description: str = ""
    region_id: str | None = None


@router.post("/security-groups/{sg_id}/rules", summary="添加安全组规则")
def authorize_security_group_rule(
    sg_id: str,
    body: SgRuleIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        p.authorize_security_group_rule(
            sg_id, body.direction, body.protocol, body.port_range,
            body.cidr, body.description, body.region_id,
        )
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云添加安全组规则异常")
        return err(3100, f"添加失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.sg_rule_add",
              f"安全组 {sg_id} 添加{body.direction}规则 {body.protocol} {body.port_range} {body.cidr}")
    return ok({"security_group_id": sg_id})


@router.delete("/security-groups/{sg_id}/rules", summary="删除安全组规则")
def revoke_security_group_rule(
    sg_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    direction: str = Query(default="ingress"),
    protocol: str = Query(default="tcp"),
    port_range: str = Query(description="端口范围，如 80/80"),
    cidr: str = Query(default="0.0.0.0/0"),
    region_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.revoke_security_group_rule(sg_id, direction, protocol, port_range, cidr, region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除安全组规则异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.sg_rule_delete",
              f"安全组 {sg_id} 删除{direction}规则 {protocol} {port_range} {cidr}")
    return ok({"security_group_id": sg_id})


class SgCreateIn(BaseModel):
    tenant_id: int
    name: str
    description: str = ""
    vpc_id: str = ""
    region_id: str | None = None


@router.post("/security-groups", summary="创建安全组")
def create_security_group(
    body: SgCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_security_group(body.name, body.description, body.vpc_id, body.region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建安全组异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.sg_create", f"创建安全组 {r.get('security_group_id')}（{body.name}）")
    return ok(r)


@router.delete("/security-groups/{sg_id}", summary="删除安全组")
def delete_security_group(
    sg_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_security_group(sg_id, region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除安全组异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.sg_delete", f"删除安全组 {sg_id}")
    return ok({"security_group_id": sg_id})


# ---------------- VPC / 交换机 ----------------
@router.get("/vpcs", summary="VPC 列表")
def list_vpcs(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_vpcs(region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 VPC 列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class VpcCreateIn(BaseModel):
    tenant_id: int
    name: str
    cidr: str
    description: str = ""
    region_id: str | None = None


@router.post("/vpcs", summary="创建 VPC")
def create_vpc(
    body: VpcCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_vpc(body.name, body.cidr, body.description, body.region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建 VPC 异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.vpc_create", f"创建 VPC {r.get('vpc_id')}（{body.name}）")
    return ok(r)


@router.delete("/vpcs/{vpc_id}", summary="删除 VPC")
def delete_vpc(
    vpc_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_vpc(vpc_id, region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除 VPC 异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.vpc_delete", f"删除 VPC {vpc_id}")
    return ok({"vpc_id": vpc_id})


@router.get("/vswitches", summary="交换机列表")
def list_vswitches(
    tenant_id: int = Query(description="租户 ID（必填）"),
    vpc_id: str = Query(default="", description="按 VPC 过滤，不填查全部"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_vswitches_full(vpc_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云交换机列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class VSwitchCreateIn(BaseModel):
    tenant_id: int
    vpc_id: str
    zone_id: str
    cidr: str
    name: str = ""
    description: str = ""
    region_id: str | None = None


@router.post("/vswitches", summary="创建交换机")
def create_vswitch(
    body: VSwitchCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_vswitch(
            body.vpc_id, body.zone_id, body.cidr,
            body.name, body.description, body.region_id,
        )
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云创建交换机异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.vswitch_create", f"创建交换机 {r.get('vswitch_id')}（VPC {body.vpc_id}）")
    return ok(r)


@router.delete("/vswitches/{vswitch_id}", summary="删除交换机")
def delete_vswitch(
    vswitch_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_vswitch(vswitch_id, region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除交换机异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.vswitch_delete", f"删除交换机 {vswitch_id}")
    return ok({"vswitch_id": vswitch_id})


# ---------------- OSS 对象存储 ----------------
# from fastapi import APIRouter, Depends, File, Query, UploadFile


@router.get("/oss/buckets", summary="OSS Bucket 列表")
def list_oss_buckets(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_buckets())
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS Bucket 列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


class OssBucketCreateIn(BaseModel):
    tenant_id: int
    bucket_name: str
    region_id: str | None = None


@router.post("/oss/buckets", summary="新建 OSS Bucket")
def create_oss_bucket(
    body: OssBucketCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_bucket(body.bucket_name.strip(), body.region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云新建 OSS Bucket 异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.oss_bucket_create", f"新建 OSS Bucket {body.bucket_name}")
    return ok(r)


@router.delete("/oss/buckets/{bucket_name}", summary="删除 OSS Bucket（仅空桶可删）")
def delete_oss_bucket(
    bucket_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_bucket(bucket_name)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除 OSS Bucket 异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.oss_bucket_delete", f"删除 OSS Bucket {bucket_name}")
    return ok({"bucket_name": bucket_name})


@router.get("/oss/buckets/{bucket_name}/objects", summary="OSS Bucket 文件列表")
def list_oss_objects(
    bucket_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    prefix: str = Query(default="", description="key 前缀过滤"),
    max_keys: int = Query(default=100, ge=1, le=1000),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_objects(bucket_name, prefix=prefix, max_keys=max_keys))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 文件列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.delete("/oss/buckets/{bucket_name}/objects", summary="删除 OSS 文件")
def delete_oss_object(
    bucket_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    key: str = Query(description="文件 key"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        p.delete_object(bucket_name, key)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云删除 OSS 文件异常")
        return err(3100, f"删除失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.oss_object_delete", f"删除 OSS 文件 {bucket_name}/{key}")
    return ok({"bucket_name": bucket_name, "key": key})


@router.get("/oss/buckets/{bucket_name}/download-url", summary="OSS 文件签名下载 URL")
def get_oss_download_url(
    bucket_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    key: str = Query(description="文件 key"),
    expires: int = Query(default=3600, ge=60, le=7 * 24 * 3600, description="有效期（秒）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok({"url": p.get_object_url(bucket_name, key, expires=expires)})
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 签名 URL 异常")
        return err(3100, f"生成失败：{str(exc)[:200]}", status=500)


# ---- OSS 分片上传会话 ----
# 方案：前端切分片（16 MiB/片）逐片传后端，后端 oss2 upload_part 转发，
# 最后 complete 合并；任一步失败前端调 abort，后端 abort 清掉已传分片不留残留。
# 会话只存进程内存（单后端容器）：{session_id: {...parts: {编号: etag}}}，
# TTL 24 小时；每次 initiate 时顺带清理过期会话并对其 OSS 分片做 abort。
# 后端重启会丢会话（前端报错后重新上传即可），OSS 侧残留分片靠过期清理/
# Bucket 生命周期兜底——这是内存会话的已知代价，换来不加表不迁移。
OSS_PART_SIZE = 16 * 1024 * 1024  # 16 MiB/片（nginx client_max_body_size 须大于此，配 32m）
OSS_MAX_PARTS = 10000  # OSS 分片上传分片数上限
OSS_MAX_UPLOAD_SIZE = OSS_PART_SIZE * OSS_MAX_PARTS  # 156 GiB
OSS_DIRECT_UPLOAD_MAX = OSS_PART_SIZE  # 单次直传只收一片以内，大文件走分片
_OSS_SESSION_TTL = 24 * 3600
_oss_sessions: dict[str, dict] = {}
_oss_sessions_lock = threading.Lock()


def _oss_sweep_expired(p, tenant_id: int) -> None:
    """清理本租户过期分片会话并 abort 其 OSS 分片（best-effort，失败只记日志）。
    异租户会话不动，留待其下次 initiate 时用自己的凭证清理。"""
    now = time.time()
    with _oss_sessions_lock:
        expired = [sid for sid, s in _oss_sessions.items()
                   if s["expires_at"] <= now and s["tenant_id"] == tenant_id]
        sessions = [_oss_sessions.pop(sid) for sid in expired]
    for s in sessions:
        try:
            p.abort_multipart_upload(s["bucket"], s["key"], s["upload_id"], s["region_id"])
        except Exception:
            log.warning("过期 OSS 分片会话 abort 失败：%s/%s", s["bucket"], s["key"])


def _oss_get_session(session_id: str, tenant_id: int, bucket_name: str, user_id: int):
    """取会话并校验归属（租户/Bucket/用户）；过期则删并返回 None。"""
    with _oss_sessions_lock:
        s = _oss_sessions.get(session_id)
        if s is None:
            return None
        if s["expires_at"] <= time.time():
            _oss_sessions.pop(session_id, None)
            return None
        if s["tenant_id"] != tenant_id or s["bucket"] != bucket_name or s["user_id"] != user_id:
            return None
        return s


@router.post("/oss/buckets/{bucket_name}/upload", summary="上传文件到 OSS Bucket（小文件直传，≤16 MiB）")
async def upload_oss_object(
    bucket_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    file: UploadFile = File(description="上传的文件"),
    prefix: str = Query(default="", description="key 前缀（目录）"),
    region_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    filename = (file.filename or "unnamed").strip() or "unnamed"
    key = f"{prefix.rstrip('/')}/{filename}" if prefix else filename
    try:
        # 多读 1 字节判超限：直传整文件进内存，只允许一片大小，大文件走分片接口
        data = await file.read(OSS_DIRECT_UPLOAD_MAX + 1)
        if len(data) > OSS_DIRECT_UPLOAD_MAX:
            return err(3002, f"文件超过 {OSS_DIRECT_UPLOAD_MAX // 1024 // 1024} MiB，"
                             "请使用分片上传（upload/initiate）", status=400)
        size = len(data)
        r = p.put_object(bucket_name, key, data, region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 上传异常")
        return err(3100, f"上传失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.oss_object_upload", f"上传 OSS 文件 {bucket_name}/{key}（{size} 字节）")
    return ok(r)


class OssUploadInitiateIn(BaseModel):
    tenant_id: int
    filename: str = ""
    prefix: str = ""
    total_size: int = 0
    region_id: str | None = None


@router.post("/oss/buckets/{bucket_name}/upload/initiate", summary="OSS 分片上传：初始化")
def initiate_oss_upload(
    bucket_name: str,
    body: OssUploadInitiateIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    filename = (body.filename or "").strip()
    if not filename:
        return err(3002, "文件名（filename）不能为空", status=400)
    if body.total_size <= 0:
        return err(3002, "文件大小（total_size）必须大于 0", status=400)
    if body.total_size > OSS_MAX_UPLOAD_SIZE:
        return err(3002, f"文件超过分片上传上限 {OSS_MAX_UPLOAD_SIZE // 1024 // 1024 // 1024} GiB"
                         f"（{OSS_PART_SIZE // 1024 // 1024} MiB/片 × {OSS_MAX_PARTS} 片）", status=400)
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    _oss_sweep_expired(p, body.tenant_id)
    key = f"{body.prefix.rstrip('/')}/{filename}" if body.prefix else filename
    try:
        upload_id = p.initiate_multipart_upload(bucket_name, key, body.region_id)
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 分片初始化异常")
        return err(3100, f"分片上传初始化失败：{str(exc)[:200]}", status=500)
    part_count = (body.total_size + OSS_PART_SIZE - 1) // OSS_PART_SIZE
    session_id = uuid.uuid4().hex
    with _oss_sessions_lock:
        _oss_sessions[session_id] = {
            "tenant_id": body.tenant_id, "bucket": bucket_name, "key": key,
            "region_id": body.region_id, "upload_id": upload_id,
            "total_size": body.total_size, "part_count": part_count,
            "parts": {}, "user_id": user.id,
            "expires_at": time.time() + _OSS_SESSION_TTL,
        }
    return ok({
        "upload_session_id": session_id, "key": key,
        "part_size": OSS_PART_SIZE, "part_count": part_count,
        "total_size": body.total_size,
    })


@router.post("/oss/buckets/{bucket_name}/upload/part", summary="OSS 分片上传：上传单个分片")
async def upload_oss_part(
    bucket_name: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    upload_session_id: str = Query(description="initiate 返回的会话 ID"),
    part_number: int = Query(description="分片编号，从 1 开始"),
    file: UploadFile = File(description="分片内容"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    s = _oss_get_session(upload_session_id, tenant_id, bucket_name, user.id)
    if s is None:
        return err(3002, "分片上传会话不存在或已过期，请重新开始上传", status=400)
    if not (1 <= part_number <= s["part_count"]):
        return err(3002, f"分片编号须在 1~{s['part_count']} 之间，收到 {part_number}", status=400)
    expected = (OSS_PART_SIZE if part_number < s["part_count"]
                else s["total_size"] - OSS_PART_SIZE * (s["part_count"] - 1))
    data = await file.read(expected + 1)
    if len(data) != expected:
        return err(3002, f"分片 {part_number} 大小应为 {expected} 字节，收到 {len(data)} 字节",
                   status=400)
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        etag = p.upload_part(bucket_name, s["key"], s["upload_id"], part_number,
                             data, s["region_id"])
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 分片上传异常")
        return err(3100, f"分片 {part_number} 上传失败：{str(exc)[:200]}", status=500)
    with _oss_sessions_lock:
        if upload_session_id in _oss_sessions:
            _oss_sessions[upload_session_id]["parts"][part_number] = etag
    return ok({"part_number": part_number, "etag": etag,
               "uploaded_parts": len(s["parts"])})


class OssUploadFinishIn(BaseModel):
    tenant_id: int
    upload_session_id: str = ""


@router.post("/oss/buckets/{bucket_name}/upload/complete", summary="OSS 分片上传：合并分片")
def complete_oss_upload(
    bucket_name: str,
    body: OssUploadFinishIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    s = _oss_get_session(body.upload_session_id, body.tenant_id, bucket_name, user.id)
    if s is None:
        return err(3002, "分片上传会话不存在或已过期，请重新开始上传", status=400)
    missing = [n for n in range(1, s["part_count"] + 1) if n not in s["parts"]]
    if missing:
        return err(3002, f"还有 {len(missing)} 个分片未上传（首个缺失：第 {missing[0]} 片），"
                         "不能合并", status=400)
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.complete_multipart_upload(
            bucket_name, s["key"], s["upload_id"],
            [(n, s["parts"][n]) for n in range(1, s["part_count"] + 1)], s["region_id"])
    except ProviderError as exc:
        # 合并失败：abort 清理已传分片，不留残留，会话一并销毁
        try:
            p.abort_multipart_upload(bucket_name, s["key"], s["upload_id"], s["region_id"])
        except Exception:
            log.warning("合并失败后 abort OSS 分片也失败：%s/%s", bucket_name, s["key"])
        with _oss_sessions_lock:
            _oss_sessions.pop(body.upload_session_id, None)
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 分片合并异常")
        return err(3100, f"分片合并失败：{str(exc)[:200]}", status=500)
    with _oss_sessions_lock:
        _oss_sessions.pop(body.upload_session_id, None)
    write_log(db, user.id, "aliyun.oss_object_upload",
              f"上传 OSS 文件 {bucket_name}/{s['key']}（{s['total_size']} 字节，分片 {s['part_count']} 片）")
    return ok({**r, "size": s["total_size"], "part_count": s["part_count"]})


@router.post("/oss/buckets/{bucket_name}/upload/abort", summary="OSS 分片上传：取消并清理分片")
def abort_oss_upload(
    bucket_name: str,
    body: OssUploadFinishIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    s = _oss_get_session(body.upload_session_id, body.tenant_id, bucket_name, user.id)
    if s is None:
        return ok({"aborted": False})  # 幂等：会话已没了视为已清理
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        p.abort_multipart_upload(bucket_name, s["key"], s["upload_id"], s["region_id"])
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 OSS 分片取消异常")
        return err(3100, f"取消分片上传失败：{str(exc)[:200]}", status=500)
    with _oss_sessions_lock:
        _oss_sessions.pop(body.upload_session_id, None)
    return ok({"aborted": True, "key": s["key"]})


# ---------------- RDS 数据库 ----------------
@router.get("/rds/instances", summary="RDS 实例列表")
def list_rds_instances(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_db_instances(region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 RDS 实例列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.get("/rds/instances/{db_id}", summary="RDS 实例详情")
def describe_rds_instance(
    db_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.describe_db_instance(db_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 RDS 实例详情异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.get("/rds/instances/{db_id}/databases", summary="RDS 实例数据库列表")
def list_rds_databases(
    db_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_db_databases(db_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 RDS 数据库列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


@router.get("/rds/instances/{db_id}/accounts", summary="RDS 实例账号列表")
def list_rds_accounts(
    db_id: str,
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.list_db_accounts(db_id, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云 RDS 账号列表异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


# ---------------- 流量监控 ----------------
@router.get("/monitoring/overview", summary="全局流量监控聚合（多实例带宽总览）")
def monitoring_overview(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认"),
    hours: int = Query(default=6, ge=1, le=72, description="回看小时数（1~72）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, tenant_id)
    if e:
        return e
    try:
        return ok(p.get_all_instances_metrics(hours, region_id))
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云全局流量监控异常")
        return err(3100, f"查询失败：{str(exc)[:200]}", status=500)


# ---------------- CDT 流量 ----------------
@router.get("/cdt-traffic", summary="CDT 流量（当月累计，定时采样最新值，只读）")
def cdt_traffic(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认地域；流量包按地域分中国内地/非中国内地两池"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回最新一次采样：流量包、已用 GB、配额、可用状态、采样时间。

    无样本时不编数字，available=False + 提示等下次采样；读数不可用时
    used_gb 为 None（绝不用 0 冒充）。
    """
    from ..providers.aliyun import CDT_POOL_LABELS, CDT_POOL_QUOTAS, cdt_pool_of

    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    pool = cdt_pool_of(region_id or tenant.region or "")
    sample = (
        db.query(models.CdtTrafficSample)
        .filter(models.CdtTrafficSample.tenant_id == tenant_id,
                models.CdtTrafficSample.pool == pool)
        .order_by(models.CdtTrafficSample.id.desc())
        .first()
    )
    if sample is None:
        return ok({
            "tenant_id": tenant_id,
            "pool": pool,
            "pool_label": CDT_POOL_LABELS[pool],
            "used_gb": None,
            "quota_gb": CDT_POOL_QUOTAS[pool],
            "used_pct": None,
            "available": False,
            "error": "暂无采样数据，定时采样每 5 分钟执行一次",
            "error_kind": "no_data",
            "sampled_at": None,
        })
    return ok({
        "tenant_id": tenant_id,
        "pool": sample.pool,
        "pool_label": CDT_POOL_LABELS.get(sample.pool, sample.pool),
        "used_gb": sample.used_gb,
        "quota_gb": sample.quota_gb,
        "used_pct": round(sample.used_gb / sample.quota_gb * 100, 2)
        if sample.used_gb is not None and sample.quota_gb else None,
        "available": sample.available,
        "error": sample.error,
        "error_kind": sample.error_kind,
        "sampled_at": sample.sampled_at.isoformat() if sample.sampled_at else None,
    })


@router.get("/cdt-protection", summary="CDT 流量保护状态（每实例阈值 + 超限标记，只读）")
def cdt_protection(
    tenant_id: int = Query(description="租户 ID（必填）"),
    region_id: str | None = Query(default=None, description="地域，不填用租户默认地域；实例列表与配额按该地域的流量包算"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回解析后的当月流量 + 每台实例的保护配置与超限标记。"""
    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    try:
        from ..services import cdt_protection_service
        return ok(cdt_protection_service.protection_status(db, tenant, region_id))
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    except Exception:
        log.exception("CDT 保护状态查询未知异常 tenant_id=%s", tenant_id)
        return err(3100, "查询失败", status=500)


class CdtThresholdIn(BaseModel):
    tenant_id: int
    instance_id: str
    region_id: str | None = None  # 实例所在地域，不传用租户默认地域（配额校验与实例校验都按它）
    threshold_gb: float | None = None  # 不传 = 不改；reset_threshold=True = 恢复默认（配额的 90%）
    reset_threshold: bool = False
    enabled: bool | None = None


@router.post("/cdt-protection/threshold", summary="设置实例 CDT 流量保护阈值")
def set_cdt_threshold(body: CdtThresholdIn, _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    if not body.instance_id.strip():
        return err(3002, "instance_id 不能为空", status=400)
    from ..providers.aliyun import CDT_POOL_QUOTAS, cdt_pool_of
    quota = CDT_POOL_QUOTAS[cdt_pool_of(body.region_id or tenant.region or "")]
    if body.threshold_gb is not None and not (0 < body.threshold_gb <= quota):
        return err(3002, f"阈值须在 (0, {quota:.0f}] GB 之间（当前流量包配额 {quota:.0f} GB）", status=400)
    try:
        provider = get_provider(tenant)
        inst = provider.get_instance(body.instance_id, region_id=body.region_id)  # 校验实例存在，顺带取显示名
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    from ..services import cdt_protection_service
    row = cdt_protection_service.get_or_create_row(db, body.tenant_id, body.instance_id, inst.name)
    old_effective = cdt_protection_service.effective_threshold(row, quota)
    if body.reset_threshold:
        row.threshold_gb = None
    elif body.threshold_gb is not None:
        row.threshold_gb = body.threshold_gb
    if body.enabled is not None:
        row.enabled = body.enabled
    new_effective = cdt_protection_service.effective_threshold(row, quota)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_threshold_set",
              f"CDT 流量保护：{inst.name}（{body.instance_id}）阈值 {old_effective:.2f} GB → "
              f"{new_effective:.2f} GB（{'自定义' if row.threshold_gb is not None else '默认 90% 配额'}）"
              f"{'' if row.enabled else '，保护已停用'}")
    return ok({
        "tenant_id": body.tenant_id,
        "instance_id": body.instance_id,
        "instance_name": inst.name,
        "threshold_gb": new_effective,
        "threshold_is_default": row.threshold_gb is None,
        "enabled": bool(row.enabled),
        "over_limit": bool(row.over_limit),
    })


# ---------------- CDT 单机保活 ----------------
class KeepaliveIn(BaseModel):
    tenant_id: int
    instance_id: str
    start_time: str | None = None  # HH:MM，每天时段开始；不填 = 不限时段
    end_time: str | None = None  # HH:MM，每天时段结束；不填 = 不限时段
    start_day: int | None = None  # 每月几号开始；不填 = 不限日期
    end_day: int | None = None  # 每月几号结束；不填 = 不限日期
    enabled: bool | None = None
    region_id: str | None = None  # 实例所在地域，不填用租户默认；创建后保活按此地域执行


@router.get("/keepalives", summary="CDT 单机保活列表（含实时状态，只读）")
def list_keepalives(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回该租户全部保活配置，每行配实时实例状态 + 窗口判定 + 超限暂缓标记。"""
    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    try:
        from ..services import cdt_keepalive_service
        return ok(cdt_keepalive_service.keepalive_status(db, tenant))
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    except Exception:
        log.exception("CDT 保活列表查询未知异常 tenant_id=%s", tenant_id)
        return err(3100, "查询失败", status=500)


@router.post("/keepalives", summary="新建 CDT 单机保活")
def create_keepalive(body: KeepaliveIn, _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    if not body.instance_id.strip():
        return err(3002, "instance_id 不能为空", status=400)
    from ..services import cdt_keepalive_service
    win_err = cdt_keepalive_service.validate_window(
        body.start_time, body.end_time, body.start_day, body.end_day)
    if win_err:
        return err(3002, win_err, status=400)
    exists = (
        db.query(models.Keepalive)
        .filter(models.Keepalive.tenant_id == body.tenant_id,
                models.Keepalive.instance_id == body.instance_id)
        .first()
    )
    if exists:
        return err(3002, "该实例已在保活列表中，请勿重复添加", status=400)
    if cdt_keepalive_service.instance_in_group(db, body.tenant_id, body.instance_id):
        return err(3002, "该实例已被换班组/均衡组接管，不能同时加入单机保活", status=400)
    try:
        provider = get_provider(tenant)
        # 实例存在校验必须在实例所在的地域查，否则非默认地域的实例会被误判不存在。
        inst = provider.get_instance(body.instance_id, region_id=body.region_id)
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    row = models.Keepalive(
        tenant_id=body.tenant_id, instance_id=body.instance_id,
        instance_name=inst.name, enabled=True if body.enabled is None else body.enabled,
        start_time=body.start_time or None, end_time=body.end_time or None,
        start_day=body.start_day, end_day=body.end_day,
        region_id=body.region_id or tenant.region or None,
    )
    db.add(row)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_keepalive_create",
              f"CDT 单机保活：为 {inst.name}（{body.instance_id}）创建保活"
              f"{'（已启用）' if row.enabled else '（已停用）'}")
    return ok({"id": row.id, "tenant_id": row.tenant_id, "instance_id": row.instance_id,
               "instance_name": row.instance_name, "enabled": bool(row.enabled)})


@router.put("/keepalives/{keepalive_id}", summary="更新 CDT 单机保活（窗口/启用开关）")
def update_keepalive(keepalive_id: int, body: KeepaliveIn,
                     _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.get(models.Keepalive, keepalive_id)
    if row is None:
        return err(3004, "保活配置不存在", status=404)
    if body.tenant_id != row.tenant_id:
        return err(3002, "tenant_id 与保活配置不符", status=400)
    from ..services import cdt_keepalive_service
    win_err = cdt_keepalive_service.validate_window(
        body.start_time, body.end_time, body.start_day, body.end_day)
    if win_err:
        return err(3002, win_err, status=400)
    old_enabled = bool(row.enabled)
    row.start_time = body.start_time or None
    row.end_time = body.end_time or None
    row.start_day = body.start_day
    row.end_day = body.end_day
    if body.enabled is not None:
        row.enabled = body.enabled
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_keepalive_update",
              f"CDT 单机保活：{row.instance_name}（{row.instance_id}）配置已更新"
              f"{'，保活已启用' if row.enabled and not old_enabled else ''}"
              f"{'，保活已停用' if old_enabled and not row.enabled else ''}")
    return ok({"id": row.id, "enabled": bool(row.enabled)})


@router.delete("/keepalives/{keepalive_id}", summary="删除 CDT 单机保活")
def delete_keepalive(keepalive_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                     _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.get(models.Keepalive, keepalive_id)
    if row is None:
        return err(3004, "保活配置不存在", status=404)
    if row.tenant_id != tenant_id:
        return err(3002, "tenant_id 与保活配置不符", status=400)
    name, iid = row.instance_name, row.instance_id
    db.delete(row)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_keepalive_delete",
              f"CDT 单机保活：已删除 {name}（{iid}）的保活配置，实例本身不受影响")
    return ok({"deleted": True})


# ---------------- CDT 联合换班（Batch 5） ----------------
class ShiftGroupIn(BaseModel):
    tenant_id: int
    name: str = ""
    rotation_mode: str = "hours"
    anchor_at: int | None = None
    enabled: bool | None = None


class ShiftMemberIn(BaseModel):
    tenant_id: int
    instance_id: str
    hours: float | None = None
    days: int | None = None
    start_time: str | None = None
    position: int | None = None
    enabled: bool | None = None
    region_id: str | None = None  # 实例所在地域，不填用租户默认；加组后换班按此地域执行


class ManualShiftIn(BaseModel):
    tenant_id: int
    target_instance_id: str | None = None


def _check_member_exclusive(db: Session, tenant_id: int, instance_id: str,
                            exclude_group_id: int | None = None,
                            kind_label: str = "换班组",
                            exclude_balance_group_id: int | None = None) -> str | None:
    """互斥校验：一台实例最多只属于一个流程（保活 / 一个换班组 / 一个均衡组）。

    kind_label 是调用方流程的名字（换班组 / 均衡组），只用于错误文案。
    返回错误文案（通过返回 None）。
    """
    ka = (
        db.query(models.Keepalive)
        .filter(models.Keepalive.tenant_id == tenant_id,
                models.Keepalive.instance_id == instance_id,
                models.Keepalive.enabled.is_(True))
        .first()
    )
    if ka is not None:
        return f"该实例已在单机保活中（已启用），不能同时加入{kind_label}"
    q = (
        db.query(models.ShiftMember)
        .join(models.ShiftGroup, models.ShiftMember.group_id == models.ShiftGroup.id)
        .filter(models.ShiftGroup.tenant_id == tenant_id,
                models.ShiftGroup.enabled.is_(True),
                models.ShiftMember.instance_id == instance_id,
                models.ShiftMember.enabled.is_(True))
    )
    if exclude_group_id is not None:
        q = q.filter(models.ShiftGroup.id != exclude_group_id)
    other = q.first()
    if other is not None:
        return f"该实例已被一个换班组接管，不能同时加入{kind_label}"
    # 均衡组（Batch 6）：成员的 tenant_id 就是实例所属账号，按它匹配。
    bq = (
        db.query(models.BalanceMember)
        .join(models.BalanceGroup, models.BalanceMember.group_id == models.BalanceGroup.id)
        .filter(models.BalanceMember.tenant_id == tenant_id,
                models.BalanceGroup.enabled.is_(True),
                models.BalanceMember.instance_id == instance_id,
                models.BalanceMember.enabled.is_(True))
    )
    if exclude_balance_group_id is not None:
        bq = bq.filter(models.BalanceGroup.id != exclude_balance_group_id)
    other_b = bq.first()
    if other_b is not None:
        return f"该实例已被一个均衡组接管，不能同时加入{kind_label}"
    return None


@router.get("/shift-groups", summary="CDT 联合换班组列表（含实时状态，只读）")
def list_shift_groups(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回该租户全部换班组，每组配成员实时状态 + 当前当班 + 下一班时间 + 熔断标记。"""
    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    try:
        from ..services import cdt_shift_service
        return ok(cdt_shift_service.shift_groups_status(db, tenant))
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    except Exception:
        log.exception("CDT 换班组列表查询未知异常 tenant_id=%s", tenant_id)
        return err(3100, "查询失败", status=500)


@router.post("/shift-groups", summary="新建 CDT 联合换班组")
def create_shift_group(body: ShiftGroupIn, _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    if not body.name.strip():
        return err(3002, "换班组名称不能为空", status=400)
    from ..services import cdt_shift_service
    mode_err = cdt_shift_service.validate_group(body.rotation_mode)
    if mode_err:
        return err(3002, mode_err, status=400)
    if body.anchor_at is not None and body.anchor_at <= 0:
        return err(3002, "anchor_at 须为正整数时间戳", status=400)
    group = models.ShiftGroup(
        tenant_id=body.tenant_id, name=body.name.strip(),
        rotation_mode=body.rotation_mode, anchor_at=body.anchor_at,
        enabled=True if body.enabled is None else body.enabled,
    )
    db.add(group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_group_create",
              f"CDT 联合换班：新建换班组 {group.name}（{cdt_shift_service.ROTATION_MODE_LABELS[body.rotation_mode]}）"
              f"{'（已启用）' if group.enabled else '（已停用）'}")
    return ok({"id": group.id, "tenant_id": group.tenant_id, "name": group.name,
               "rotation_mode": group.rotation_mode, "enabled": bool(group.enabled)})


@router.put("/shift-groups/{group_id}", summary="更新 CDT 联合换班组（名称/模式/启用开关）")
def update_shift_group(group_id: int, body: ShiftGroupIn,
                       _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    if not body.name.strip():
        return err(3002, "换班组名称不能为空", status=400)
    from ..services import cdt_shift_service
    mode_err = cdt_shift_service.validate_group(body.rotation_mode)
    if mode_err:
        return err(3002, mode_err, status=400)
    old_enabled = bool(group.enabled)
    old_mode = group.rotation_mode
    group.name = body.name.strip()
    group.rotation_mode = body.rotation_mode
    if body.anchor_at is not None:
        group.anchor_at = body.anchor_at
    if body.enabled is not None:
        group.enabled = body.enabled
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_group_update",
              f"CDT 联合换班：{group.name} 配置已更新"
              + (f"，轮换模式由 {old_mode} 改为 {group.rotation_mode}" if old_mode != group.rotation_mode else "")
              + (f"，换班已启用" if group.enabled and not old_enabled else "")
              + (f"，换班已停用" if old_enabled and not group.enabled else ""))
    return ok({"id": group.id, "enabled": bool(group.enabled)})


@router.delete("/shift-groups/{group_id}", summary="删除 CDT 联合换班组（成员与班次记录一并删除）")
def delete_shift_group(group_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                       _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    name = group.name
    db.delete(group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_group_delete",
              f"CDT 联合换班：已删除换班组 {name}（成员与班次记录一并删除，实例本身不受影响）")
    return ok({"deleted": True})


@router.post("/shift-groups/{group_id}/members", summary="向换班组添加成员")
def add_shift_member(group_id: int, body: ShiftMemberIn,
                     _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if not body.instance_id.strip():
        return err(3002, "instance_id 不能为空", status=400)
    from ..services import cdt_shift_service
    cred_err = cdt_shift_service.validate_member_for_mode(
        group.rotation_mode, body.hours, body.days, body.start_time)
    if cred_err:
        return err(3002, cred_err, status=400)
    exists = (
        db.query(models.ShiftMember)
        .filter(models.ShiftMember.group_id == group_id,
                models.ShiftMember.instance_id == body.instance_id)
        .first()
    )
    if exists:
        return err(3002, "该实例已在本组中，请勿重复添加", status=400)
    exclusive_err = _check_member_exclusive(db, body.tenant_id, body.instance_id,
                                            exclude_group_id=group_id)
    if exclusive_err:
        return err(3002, exclusive_err, status=400)
    if group.rotation_mode == "timetable":
        clash = (
            db.query(models.ShiftMember)
            .filter(models.ShiftMember.group_id == group_id,
                    models.ShiftMember.start_time == body.start_time)
            .first()
        )
        if clash:
            return err(3002, f"上班时刻 {body.start_time} 已被组内另一成员占用", status=400)
    try:
        provider = get_provider(tenant)
        # 实例存在校验必须在实例所在的地域查，否则非默认地域的实例会被误判不存在。
        inst = provider.get_instance(body.instance_id, region_id=body.region_id)
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    max_pos = (
        db.query(models.ShiftMember.position)
        .filter(models.ShiftMember.group_id == group_id)
        .order_by(models.ShiftMember.position.desc())
        .first()
    )
    member = models.ShiftMember(
        group_id=group_id, instance_id=body.instance_id, instance_name=inst.name,
        hours=body.hours if body.hours is not None else 12.0,
        days=body.days if body.days is not None else 10,
        start_time=body.start_time or None,
        position=body.position if body.position is not None else (max_pos[0] + 1 if max_pos else 0),
        enabled=True if body.enabled is None else body.enabled,
        region_id=body.region_id or tenant.region or None,
    )
    db.add(member)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_member_add",
              f"CDT 联合换班：{inst.name}（{body.instance_id}）已加入换班组 {group.name}")
    return ok({"id": member.id, "group_id": group_id, "instance_id": member.instance_id,
               "instance_name": member.instance_name, "enabled": bool(member.enabled)})


@router.put("/shift-groups/{group_id}/members/{member_id}", summary="更新换班组成员（排班凭据/顺序/启用开关）")
def update_shift_member(group_id: int, member_id: int, body: ShiftMemberIn,
                        _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    member = db.get(models.ShiftMember, member_id)
    if member is None or member.group_id != group_id:
        return err(3004, "换班组成员不存在", status=404)
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    from ..services import cdt_shift_service
    cred_err = cdt_shift_service.validate_member_for_mode(
        group.rotation_mode, body.hours, body.days, body.start_time)
    if cred_err:
        return err(3002, cred_err, status=400)
    if group.rotation_mode == "timetable" and body.start_time:
        clash = (
            db.query(models.ShiftMember)
            .filter(models.ShiftMember.group_id == group_id,
                    models.ShiftMember.start_time == body.start_time,
                    models.ShiftMember.id != member_id)
            .first()
        )
        if clash:
            return err(3002, f"上班时刻 {body.start_time} 已被组内另一成员占用", status=400)
    if body.hours is not None:
        member.hours = body.hours
    if body.days is not None:
        member.days = body.days
    if body.start_time is not None:
        member.start_time = body.start_time or None
    if body.position is not None:
        member.position = body.position
    if body.enabled is not None:
        member.enabled = body.enabled
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_member_update",
              f"CDT 联合换班：换班组 {group.name} 成员 {member.instance_name}（{member.instance_id}）配置已更新")
    return ok({"id": member.id, "enabled": bool(member.enabled)})


@router.delete("/shift-groups/{group_id}/members/{member_id}", summary="从换班组移除成员")
def delete_shift_member(group_id: int, member_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                        _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    member = db.get(models.ShiftMember, member_id)
    if member is None or member.group_id != group_id:
        return err(3004, "换班组成员不存在", status=404)
    group = db.get(models.ShiftGroup, group_id)
    if group is None or group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    name, iid = member.instance_name, member.instance_id
    db.delete(member)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_member_delete",
              f"CDT 联合换班：{name}（{iid}）已移出换班组 {group.name}，实例本身不受影响")
    return ok({"deleted": True})


@router.post("/shift-groups/{group_id}/manual-shift", summary="手动换班：立即换到下一台或指定成员")
def manual_shift_group(group_id: int, body: ManualShiftIn,
                       _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    if not group.enabled:
        return err(3002, "换班组已停用，请先启用", status=400)
    if group.breaker:
        return err(3002, "换班组已熔断，请先重置熔断再手动换班", status=400)
    from ..services import cdt_shift_service
    try:
        target, note = cdt_shift_service.manual_shift(
            db, group, (body.target_instance_id or "").strip() or None)
    except ValueError as exc:
        return err(3002, str(exc), status=400)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_manual",
              f"CDT 联合换班：{group.name} 手动换班——{note}")
    return ok({"group_id": group.id, "target_instance_id": target.instance_id,
               "target_instance_name": target.instance_name, "note": note})


@router.post("/shift-groups/{group_id}/reset-breaker", summary="重置换班组熔断")
def reset_shift_breaker(group_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                        _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    if not group.breaker:
        return err(3002, "换班组未熔断，无需重置", status=400)
    from ..services import cdt_shift_service
    reason = group.breaker_reason or ""
    cdt_shift_service.reset_breaker(db, group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_shift_breaker_reset",
              f"CDT 联合换班：{group.name} 熔断已人工重置（原原因：{reason}），下轮恢复换班")
    return ok({"id": group.id, "breaker": False})


@router.get("/shift-groups/{group_id}/runs", summary="换班组班次历史（只读）")
def list_shift_runs(
    group_id: int,
    tenant_id: int = Query(description="租户 ID（必填）"),
    limit: int = Query(50, description="最多返回条数"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.get(models.ShiftGroup, group_id)
    if group is None:
        return err(3004, "换班组不存在", status=404)
    if group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与换班组不符", status=400)
    from ..services import cdt_shift_service
    return ok(cdt_shift_service.shift_runs(db, group_id, limit))


# ---------------- CDT 流量均衡 ----------------
class BalanceGroupIn(BaseModel):
    tenant_id: int
    name: str = ""
    eval_period_hours: int = 6
    diff_threshold_gb: float = 10.0
    enabled: bool | None = None


class BalanceMemberIn(BaseModel):
    tenant_id: int
    instance_id: str
    position: int | None = None
    enabled: bool | None = None
    region_id: str | None = None  # 实例所在地域，不填用成员租户默认地域；加组后均衡按此地域执行
    off_duty_action: str | None = None  # 下班后：stop 停机（默认）/ keep_running 保持运行


class ManualSwitchIn(BaseModel):
    tenant_id: int
    member_id: int | None = None  # 不传 = 切到用量最少的可用成员


@router.get("/balance-groups", summary="CDT 流量均衡组列表（含实时状态，只读）")
def list_balance_groups(
    tenant_id: int = Query(description="租户 ID（必填）"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回该租户归属的全部均衡组，每组配成员实时状态 + 各成员流量 + 在跑成员 + 下次评估 + 阶段。"""
    tenant = db.get(models.Tenant, tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    try:
        from ..services import cdt_balance_service
        return ok(cdt_balance_service.balance_groups_status(db, tenant))
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    except Exception:
        log.exception("CDT 均衡组列表查询未知异常 tenant_id=%s", tenant_id)
        return err(3100, "查询失败", status=500)


@router.post("/balance-groups", summary="新建 CDT 流量均衡组")
def create_balance_group(body: BalanceGroupIn, _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "该租户不是阿里云账号", status=400)
    if not body.name.strip():
        return err(3002, "均衡组名称不能为空", status=400)
    from ..services import cdt_balance_service
    cfg_err = cdt_balance_service.validate_group(body.eval_period_hours, body.diff_threshold_gb)
    if cfg_err:
        return err(3002, cfg_err, status=400)
    group = models.BalanceGroup(
        tenant_id=body.tenant_id, name=body.name.strip(),
        eval_period_hours=body.eval_period_hours,
        diff_threshold_gb=body.diff_threshold_gb,
        min_duty_minutes=cdt_balance_service.MIN_DUTY_MINUTES,
        enabled=True if body.enabled is None else body.enabled,
    )
    db.add(group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_group_create",
              f"CDT 流量均衡：新建均衡组 {group.name}（每 {group.eval_period_hours} 小时评估，"
              f"差值阈值 {group.diff_threshold_gb:.2f} GB，最短当班 30 分钟）"
              f"{'（已启用）' if group.enabled else '（已停用）'}")
    return ok({"id": group.id, "tenant_id": group.tenant_id, "name": group.name,
               "eval_period_hours": group.eval_period_hours,
               "diff_threshold_gb": group.diff_threshold_gb,
               "enabled": bool(group.enabled)})


@router.put("/balance-groups/{group_id}", summary="更新 CDT 流量均衡组（名称/评估周期/差值阈值/启用开关）")
def update_balance_group(group_id: int, body: BalanceGroupIn,
                         _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    if not body.name.strip():
        return err(3002, "均衡组名称不能为空", status=400)
    from ..services import cdt_balance_service
    cfg_err = cdt_balance_service.validate_group(body.eval_period_hours, body.diff_threshold_gb)
    if cfg_err:
        return err(3002, cfg_err, status=400)
    old_enabled = bool(group.enabled)
    old_period = group.eval_period_hours
    group.name = body.name.strip()
    group.eval_period_hours = body.eval_period_hours
    group.diff_threshold_gb = body.diff_threshold_gb
    if body.eval_period_hours != old_period:
        # 评估周期变了，整点边界语义也变了：清掉上次评估点，下轮按新周期评估。
        group.last_eval_slot = None
    if body.enabled is not None:
        group.enabled = body.enabled
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_group_update",
              f"CDT 流量均衡：{group.name} 配置已更新"
              + (f"，评估周期由 {old_period} 小时改为 {group.eval_period_hours} 小时" if old_period != group.eval_period_hours else "")
              + (f"，均衡已启用" if group.enabled and not old_enabled else "")
              + (f"，均衡已停用" if old_enabled and not group.enabled else ""))
    return ok({"id": group.id, "enabled": bool(group.enabled)})


@router.delete("/balance-groups/{group_id}", summary="删除 CDT 流量均衡组（成员与评估记录一并删除）")
def delete_balance_group(group_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                         _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    name = group.name
    db.delete(group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_group_delete",
              f"CDT 流量均衡：已删除均衡组 {name}（成员与评估记录一并删除，实例本身不受影响）")
    return ok({"deleted": True})


@router.post("/balance-groups/{group_id}/members", summary="向均衡组添加成员")
def add_balance_member(group_id: int, body: BalanceMemberIn,
                       _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    # 成员租户可以与组归属租户不同（一账号一台），但必须是真实存在的阿里云租户。
    tenant = db.get(models.Tenant, body.tenant_id)
    if tenant is None:
        return err(2001, "租户不存在", status=404)
    if (getattr(tenant, "provider", None) or "") != "aliyun":
        return err(2002, "成员租户不是阿里云账号", status=400)
    if not body.instance_id.strip():
        return err(3002, "instance_id 不能为空", status=400)
    from ..services import cdt_balance_service
    off_err = cdt_balance_service.validate_off_duty_action(body.off_duty_action)
    if off_err:
        return err(3002, off_err, status=400)
    exists = (
        db.query(models.BalanceMember)
        .filter(models.BalanceMember.group_id == group_id,
                models.BalanceMember.instance_id == body.instance_id)
        .first()
    )
    if exists:
        return err(3002, "该实例已在本组中，请勿重复添加", status=400)
    exclusive_err = _check_member_exclusive(db, body.tenant_id, body.instance_id,
                                            kind_label="均衡组",
                                            exclude_balance_group_id=group_id)
    if exclusive_err:
        return err(3002, exclusive_err, status=400)
    account_err = cdt_balance_service.validate_member_account(db, group_id, body.tenant_id)
    if account_err:
        return err(3002, account_err, status=400)
    try:
        provider = get_provider(tenant)
        # 实例存在校验必须在实例所在的地域查，否则非默认地域的实例会被误判不存在。
        inst = provider.get_instance(body.instance_id, region_id=body.region_id)
    except ProviderError as exc:
        return err(exc.code, exc.message, status=exc.http_status)
    max_pos = (
        db.query(models.BalanceMember.position)
        .filter(models.BalanceMember.group_id == group_id)
        .order_by(models.BalanceMember.position.desc())
        .first()
    )
    member = models.BalanceMember(
        group_id=group_id, tenant_id=body.tenant_id, instance_id=body.instance_id,
        instance_name=inst.name,
        position=body.position if body.position is not None else (max_pos[0] + 1 if max_pos else 0),
        enabled=True if body.enabled is None else body.enabled,
        region_id=body.region_id or tenant.region or None,
        off_duty_action=body.off_duty_action or cdt_balance_service.DEFAULT_OFF_DUTY_ACTION,
    )
    db.add(member)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_member_add",
              f"CDT 流量均衡：{inst.name}（{body.instance_id}，租户 {tenant.name}）"
              f"已加入均衡组 {group.name}"
              f"（下班后：{'保持运行' if member.off_duty_action == 'keep_running' else '停机'}）")
    return ok({"id": member.id, "group_id": group_id, "instance_id": member.instance_id,
               "instance_name": member.instance_name, "enabled": bool(member.enabled),
               "off_duty_action": member.off_duty_action})


@router.put("/balance-groups/{group_id}/members/{member_id}", summary="更新均衡组成员（顺序/启用开关/下班后）")
def update_balance_member(group_id: int, member_id: int, body: BalanceMemberIn,
                          _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    member = db.get(models.BalanceMember, member_id)
    if member is None or member.group_id != group_id:
        return err(3004, "均衡组成员不存在", status=404)
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if body.tenant_id != member.tenant_id:
        return err(3002, "成员租户不可更改，如需换账号请先移除再重新添加", status=400)
    from ..services import cdt_balance_service
    off_err = cdt_balance_service.validate_off_duty_action(body.off_duty_action)
    if off_err:
        return err(3002, off_err, status=400)
    if body.position is not None:
        member.position = body.position
    if body.enabled is not None:
        member.enabled = body.enabled
    if body.off_duty_action is not None:
        member.off_duty_action = body.off_duty_action
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_member_update",
              f"CDT 流量均衡：均衡组 {group.name} 成员 {member.instance_name}（{member.instance_id}）配置已更新"
              f"（下班后：{'保持运行' if member.off_duty_action == 'keep_running' else '停机'}）")
    return ok({"id": member.id, "enabled": bool(member.enabled),
               "off_duty_action": cdt_balance_service.off_duty_action_of(member)})


@router.delete("/balance-groups/{group_id}/members/{member_id}", summary="从均衡组移除成员")
def delete_balance_member(group_id: int, member_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                          _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    member = db.get(models.BalanceMember, member_id)
    if member is None or member.group_id != group_id:
        return err(3004, "均衡组成员不存在", status=404)
    group = db.get(models.BalanceGroup, group_id)
    if group is None or group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    name, iid = member.instance_name, member.instance_id
    db.delete(member)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_member_delete",
              f"CDT 流量均衡：{name}（{iid}）已移出均衡组 {group.name}，实例本身不受影响")
    return ok({"deleted": True})


@router.post("/balance-groups/{group_id}/evaluate", summary="手动立即评估：越过整点边界强制评估一次")
def evaluate_balance_group(group_id: int, body: BalanceGroupIn,
                           _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    if not group.enabled:
        return err(3002, "均衡组已停用，请先启用", status=400)
    if group.exhausted:
        return err(3002, "均衡组已耗尽，请先重置耗尽再手动评估", status=400)
    from ..services import cdt_balance_service
    action = cdt_balance_service.evaluate_group_now(db, group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_evaluate",
              f"CDT 流量均衡：{group.name} 手动立即评估，结果：{action}")
    return ok({"group_id": group.id, "action": action})


@router.post("/balance-groups/{group_id}/manual-switch",
             summary="手动切换：跳过差值阈值与最短当班，立即切到指定成员或用量最少的可用成员")
def manual_switch_balance_group(group_id: int, body: ManualSwitchIn,
                                _user: models.User = Depends(get_current_user),
                                db: Session = Depends(get_db)):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if body.tenant_id != group.tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    if not group.enabled:
        return err(3002, "均衡组已停用，请先启用再手动切换", status=400)
    if group.exhausted:
        return err(3002, "均衡组已耗尽（熔断），请先重置耗尽再手动切换", status=400)
    from ..services import cdt_balance_service
    try:
        result = cdt_balance_service.manual_switch(db, group, body.member_id)
    except cdt_balance_service.ManualSwitchError as exc:
        db.rollback()
        return err(exc.code, str(exc), status=exc.status)
    db.commit()
    target = result["target"]
    write_log(db, _user.id, "aliyun.cdt_balance_manual_switch",
              f"CDT 流量均衡：{group.name} 手动切换（跳过差值阈值与最短当班判定）——{result['note']}")
    if result["action"] == "error":
        return err(3002, result["note"], status=400)
    return ok({"group_id": group.id, "action": result["action"],
               "target_member_id": target.id,
               "target_instance_id": target.instance_id,
               "target_instance_name": target.instance_name,
               "note": result["note"]})


@router.post("/balance-groups/{group_id}/reset-exhausted", summary="重置均衡组耗尽")
def reset_balance_exhausted(group_id: int, tenant_id: int = Query(description="租户 ID（必填）"),
                            _user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    if not group.exhausted:
        return err(3002, "均衡组未耗尽，无需重置", status=400)
    from ..services import cdt_balance_service
    reason = group.exhausted_reason or ""
    cdt_balance_service.reset_exhausted(db, group)
    db.commit()
    write_log(db, _user.id, "aliyun.cdt_balance_exhausted_reset",
              f"CDT 流量均衡：{group.name} 耗尽已人工重置（原原因：{reason}），下轮恢复评估")
    return ok({"id": group.id, "exhausted": False})


@router.get("/balance-groups/{group_id}/runs", summary="均衡组评估历史（只读）")
def list_balance_runs(
    group_id: int,
    tenant_id: int = Query(description="租户 ID（必填）"),
    limit: int = Query(50, description="最多返回条数"),
    _user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.get(models.BalanceGroup, group_id)
    if group is None:
        return err(3004, "均衡组不存在", status=404)
    if group.tenant_id != tenant_id:
        return err(3002, "tenant_id 与均衡组不符", status=400)
    from ..services import cdt_balance_service
    return ok(cdt_balance_service.balance_runs(db, group_id, limit))


# ---------------- 新建实例（按量付费） ----------------
class AliInstanceCreateIn(BaseModel):
    tenant_id: int
    region_id: str
    zone_id: str = ""
    image_id: str
    instance_type: str
    vswitch_id: str
    security_group_id: str
    instance_name: str = "panel-instance"
    system_disk_category: str = "cloud_essd"
    system_disk_size: int = 40
    bandwidth_out: int = 5
    internet_charge_type: str = "PayByTraffic"
    password: str = ""


@router.post("/instances", summary="新建按量付费实例")
def create_ali_instance(
    body: AliInstanceCreateIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p, e = _get_aliyun(db, body.tenant_id)
    if e:
        return e
    try:
        r = p.create_instance(body.model_dump())
    except ProviderError as exc:
        return _handle(exc)
    except Exception as exc:
        log.exception("阿里云新建实例异常")
        return err(3100, f"创建失败：{str(exc)[:200]}", status=500)
    write_log(db, user.id, "aliyun.instance_create",
              f"新建按量付费实例 {r.get('instance_ids')}（{body.instance_type}，{body.region_id}）")
    return ok(r)
