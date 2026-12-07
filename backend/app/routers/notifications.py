"""通知渠道路由：Telegram / 邮件配置的 CRUD + 测试发送。

安全：列表/详情输出时 bot_token、smtp_pass 等敏感字段脱敏；
更新支持部分字段（config_json 做浅合并）。
"""
import json

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..core.audit import write_log
from ..core.deps import get_current_user, get_db
from ..core.response import err, ok
from ..db import models
from ..services import notification_service as ns

router = APIRouter(prefix="/notifications", tags=["通知"])

VALID_TYPES = ("telegram", "email", "webhook")

# 各类型创建时的必填配置项
REQUIRED_FIELDS = {
    "telegram": ("bot_token", "chat_id"),
    "email": ("smtp_host", "to_addrs"),
    "webhook": ("webhook_url",),
}


class NotificationCreate(BaseModel):
    type: str
    name: str = ""
    config_json: dict = {}
    enabled: bool = True


class NotificationUpdate(BaseModel):
    name: str | None = None
    config_json: dict | None = None  # 传则与已有配置浅合并
    enabled: bool | None = None


def _to_out(c: models.NotificationConfig) -> dict:
    cfg = ns.parse_config(c.config_json)
    return {
        "id": c.id,
        "type": c.type,
        "name": c.name,
        "config": ns.mask_config(cfg),  # 脱敏输出
        "enabled": c.enabled,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _check_required(cfg: dict, channel_type: str) -> str | None:
    """返回缺失的必填项描述，无缺失返回 None。"""
    missing = [f for f in REQUIRED_FIELDS[channel_type] if not cfg.get(f)]
    if missing:
        return "、".join(missing)
    if channel_type == "webhook":
        url = str(cfg.get("webhook_url") or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return "webhook_url 须以 http:// 或 https:// 开头"
    return None


@router.get("/event-settings", summary="CDT 通知事件开关")
def get_event_settings(db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    """返回 {类别: 是否发送}；无记录的类别默认开。非 CDT 通知不受开关控制。"""
    return ok(ns.get_event_settings(db))


@router.put("/event-settings", summary="更新 CDT 通知事件开关（部分更新）")
def update_event_settings(
    body: dict[str, bool],
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """请求体为 {类别: bool}，只传要改的类别，保存即生效。未知类别返回 6004。"""
    try:
        settings = ns.set_event_settings(db, body)
    except ValueError as exc:
        db.rollback()
        return err(6004, str(exc), status=400)
    changed = "、".join(f"{k}={'开' if v else '关'}" for k, v in body.items()) or "无变更"
    write_log(db, user.id, "notification.event_settings", f"更新 CDT 通知事件开关：{changed}")
    return ok(settings)


@router.get("", summary="通知渠道列表")
def list_configs(db: Session = Depends(get_db), _user: models.User = Depends(get_current_user)):
    rows = db.query(models.NotificationConfig).order_by(models.NotificationConfig.id).all()
    return ok([_to_out(c) for c in rows])


@router.post("", summary="创建通知渠道")
def create_config(
    body: NotificationCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    if body.type not in VALID_TYPES:
        return err(6001, f"不支持的渠道类型：{body.type}，可选 telegram / email / webhook", status=400)
    missing = _check_required(body.config_json, body.type)
    if missing:
        return err(6002, f"配置缺失必填项：{missing}", status=400)
    cfg = models.NotificationConfig(
        type=body.type,
        name=body.name,
        config_json=json.dumps(
            ns.prepare_config_for_store(body.type, dict(body.config_json)), ensure_ascii=False
        ),
        enabled=body.enabled,
    )
    db.add(cfg)
    db.commit()
    db.refresh(cfg)
    write_log(db, user.id, "notification.create", f"创建通知渠道 {cfg.name}（{cfg.type}）")
    return ok(_to_out(cfg))


@router.put("/{config_id}", summary="更新通知渠道（支持部分字段）")
def update_config(
    config_id: int,
    body: NotificationUpdate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    cfg = db.get(models.NotificationConfig, config_id)
    if cfg is None:
        return err(6003, "通知渠道不存在", status=404)
    if body.name is not None:
        cfg.name = body.name
    if body.enabled is not None:
        cfg.enabled = body.enabled
    if body.config_json is not None:
        merged = ns.parse_config(cfg.config_json)
        merged.update(body.config_json)  # 浅合并：只传要改的字段
        merged = ns.prepare_config_for_store(cfg.type, merged, ns.parse_config(cfg.config_json))
        cfg.config_json = json.dumps(merged, ensure_ascii=False)
        missing = _check_required(merged, cfg.type)
        if missing:
            db.rollback()
            return err(6002, f"配置缺失必填项：{missing}", status=400)
    db.commit()
    write_log(db, user.id, "notification.update", f"更新通知渠道 {cfg.name}")
    return ok(_to_out(cfg))


@router.delete("/{config_id}", summary="删除通知渠道")
def delete_config(
    config_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    cfg = db.get(models.NotificationConfig, config_id)
    if cfg is None:
        return err(6003, "通知渠道不存在", status=404)
    db.delete(cfg)
    db.commit()
    write_log(db, user.id, "notification.delete", f"删除通知渠道 {cfg.name}")
    return ok(msg="删除成功")


@router.post("/{config_id}/test", summary="发送测试消息")
def test_config(
    config_id: int,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    cfg = db.get(models.NotificationConfig, config_id)
    if cfg is None:
        return err(6003, "通知渠道不存在", status=404)
    result = ns.send_to_one(
        cfg, ns.parse_config(cfg.config_json), "zy-panel 测试通知", "这是一条测试消息，说明该通知渠道工作正常。", event="test"
    )
    return ok(result)
