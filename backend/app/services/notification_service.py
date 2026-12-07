"""通知渠道服务：Telegram / 邮件 / Webhook。

设计：
- send_to_all(title, body, event="notification")：聚合所有 enabled 渠道发送，单个渠道失败不影响其他
- 函数内部自行创建 DB session（SessionLocal），可在 worker、定时任务等
  无请求上下文的地方调用；异步上下文中请用 asyncio.to_thread 包裹
- Telegram：httpx POST Bot API；Email：smtplib 纯文本邮件
- Webhook：httpx POST JSON 到配置的 URL；配了密钥时用 HMAC-SHA256
  对原始请求体签名，放 X-ZyPanel-Signature 头；密钥经 Fernet 加密存储
  （注意：Telegram bot_token / SMTP 密码目前是明文存 config_json、仅输出
  脱敏，webhook_secret 比它们多做了一层 Fernet 加密）
"""
import hashlib
import hmac
import json
import logging
import smtplib
from datetime import datetime, timezone
from email.mime.text import MIMEText
from email.utils import formatdate

import httpx

from ..db import models
from ..db.session import SessionLocal

log = logging.getLogger(__name__)

TELEGRAM_TIMEOUT_SEC = 15
SMTP_TIMEOUT_SEC = 20
WEBHOOK_TIMEOUT_SEC = 10

# CDT 通知事件类别：只有这些类别受 notify_on_<类别> 开关控制。
# 非 CDT 通知继续用默认 "notification"（或 "test"），不在表内，永不拦截。
NOTIFY_EVENT_CATEGORIES = (
    "shift",          # 换班完成 / 手动换班
    "failover",       # 故障转移
    "balance",        # 均衡切换完成 / 手动均衡
    "balance_error",  # 均衡异常 / 耗尽
    "recovery",       # 抢占恢复 / 保活拉起恢复
    "breaker",        # 全局熔断（换班熔断）
    "limit_stop",     # 超限停机
    "keepalive",      # 保活相关
    "error",          # 其他 CDT 异常
)

_OFF_VALUES = {"0", "false", "off", "no"}


def _setting_key(category: str) -> str:
    return f"notify_on_{category}"


def get_event_settings(db=None) -> dict[str, bool]:
    """读全部类别开关；无记录 = 开（默认全开）。db 为 None 时自建 session。"""
    own = db is None
    if own:
        db = SessionLocal()
    try:
        rows = {
            r.key: r.value
            for r in db.query(models.SystemSetting)
            .filter(models.SystemSetting.key.in_([_setting_key(c) for c in NOTIFY_EVENT_CATEGORIES]))
            .all()
        }
        return {
            c: str(rows.get(_setting_key(c), "1")).strip().lower() not in _OFF_VALUES
            for c in NOTIFY_EVENT_CATEGORIES
        }
    finally:
        if own:
            db.close()


def set_event_settings(db, updates: dict[str, bool]) -> dict[str, bool]:
    """部分更新类别开关并提交，返回更新后的全量开关。未知类别抛 ValueError。"""
    unknown = [k for k in updates if k not in NOTIFY_EVENT_CATEGORIES]
    if unknown:
        raise ValueError(f"未知通知事件类别：{'、'.join(sorted(unknown))}")
    for category, enabled in updates.items():
        key = _setting_key(category)
        row = db.get(models.SystemSetting, key)
        value = "1" if enabled else "0"
        if row is None:
            db.add(models.SystemSetting(key=key, value=value, is_secret=False))
        else:
            row.value = value
    db.commit()
    return get_event_settings(db)


def is_event_enabled(event: str) -> bool:
    """该事件是否允许发送：非 CDT 类别（含 notification / test）永不拦截。"""
    if event not in NOTIFY_EVENT_CATEGORIES:
        return True
    try:
        return get_event_settings()[event]
    except Exception:
        # 读开关失败时宁可发，不因设置读取异常吞掉告警
        log.exception("读取通知事件开关失败 event=%s，按开启处理", event)
        return True


# 需要脱敏的敏感字段
SENSITIVE_FIELDS = {"bot_token", "smtp_pass", "webhook_secret"}

# Fernet 密文固定以 gAAAAA 开头（0x80 版本字节 + 时间戳的 base64），用它区分明文与密文
FERNET_PREFIX = "gAAAAA"


def _get_fernet():
    """复用 cloudflare_service 的 Fernet 实例（与 update_service 同款做法）。"""
    from .cloudflare_service import _get_fernet as _cf_fernet

    return _cf_fernet()


def encrypt_webhook_secret(plain: str) -> str:
    """明文密钥 → Fernet 密文。"""
    return _get_fernet().encrypt(plain.encode()).decode()


def decrypt_webhook_secret(value: str) -> str:
    """密文 → 明文；非密文（历史明文）原样返回；解密失败记日志并返回空串。"""
    if not value:
        return ""
    if not value.startswith(FERNET_PREFIX):
        return value
    try:
        return _get_fernet().decrypt(value.encode()).decode()
    except Exception:
        log.warning("webhook_secret 解密失败（FERNET_KEY 与加密时不一致），本次不签名")
        return ""


def mask_value(value: str) -> str:
    """只保留前 4 位，其余打码。"""
    if not value:
        return ""
    return value[:4] + "****" if len(value) > 4 else "****"


def mask_config(cfg: dict) -> dict:
    """返回脱敏后的配置副本（用于列表/详情输出）。"""
    return {k: (mask_value(str(v)) if k in SENSITIVE_FIELDS else v) for k, v in cfg.items()}


def prepare_config_for_store(channel_type: str, new_cfg: dict, existing_cfg: dict | None = None) -> dict:
    """入库前归一化配置（目前只处理 webhook_secret 的加密）。

    - 非 webhook 渠道：原样返回。
    - webhook_secret 为空串：删掉该键（表示清除密钥）。
    - 值为脱敏回显（如 gAAA****）：恢复已存的值；无已存值则删掉该键。
    - 已是 Fernet 密文（gAAAAA 开头）：原样保留。
    - 其余明文：Fernet 加密后存入。
    """
    if channel_type != "webhook":
        return new_cfg
    cfg = dict(new_cfg)
    if "webhook_secret" not in cfg:
        return cfg
    value = cfg.get("webhook_secret")
    if not value:
        cfg.pop("webhook_secret", None)
        return cfg
    if isinstance(value, str) and value.endswith("****"):
        stored = (existing_cfg or {}).get("webhook_secret")
        if stored:
            cfg["webhook_secret"] = stored
        else:
            cfg.pop("webhook_secret", None)
        return cfg
    if isinstance(value, str) and value.startswith(FERNET_PREFIX):
        return cfg
    cfg["webhook_secret"] = encrypt_webhook_secret(str(value))
    return cfg


def parse_config(raw: str | None) -> dict:
    try:
        return json.loads(raw or "{}") or {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _load_enabled() -> list[tuple[models.NotificationConfig, dict]]:
    db = SessionLocal()
    try:
        rows = (
            db.query(models.NotificationConfig)
            .filter(models.NotificationConfig.enabled.is_(True))
            .order_by(models.NotificationConfig.id)
            .all()
        )
        return [(r, parse_config(r.config_json)) for r in rows]
    finally:
        db.close()


def send_telegram(cfg: dict, title: str, body: str, event: str = "notification") -> tuple[bool, str]:
    """发送 Telegram 消息。返回 (是否成功, 说明)。event 仅为统一发送器签名，Telegram 不用。"""
    token = (cfg.get("bot_token") or "").strip()
    chat_id = str(cfg.get("chat_id") or "").strip()
    if not token or not chat_id:
        return False, "配置缺失：bot_token / chat_id"
    text = f"<b>{title}</b>\n{body}"
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=TELEGRAM_TIMEOUT_SEC,
        )
        if resp.status_code == 200 and resp.json().get("ok"):
            return True, "发送成功"
        return False, f"Telegram API 返回 {resp.status_code}：{resp.text[:200]}"
    except Exception as exc:
        return False, f"发送异常：{exc}"


def send_email(cfg: dict, title: str, body: str, event: str = "notification") -> tuple[bool, str]:
    """发送邮件（纯文本）。返回 (是否成功, 说明)。event 仅为统一发送器签名，邮件不用。"""
    host = (cfg.get("smtp_host") or "").strip()
    port = int(cfg.get("smtp_port") or 587)
    user = (cfg.get("smtp_user") or "").strip()
    password = cfg.get("smtp_pass") or ""
    from_addr = (cfg.get("from_addr") or user).strip()
    to_addrs = cfg.get("to_addrs") or []
    use_tls = bool(cfg.get("use_tls", True))
    if not host or not to_addrs:
        return False, "配置缺失：smtp_host / to_addrs"
    if isinstance(to_addrs, str):
        to_addrs = [to_addrs]

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = title
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    msg["Date"] = formatdate(localtime=True)
    try:
        if use_tls and port == 465:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT_SEC)
        else:
            smtp = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SEC)
        with smtp:
            if use_tls and port != 465:
                smtp.starttls()
            if user:
                smtp.login(user, password)
            smtp.sendmail(from_addr, to_addrs, msg.as_string())
        return True, f"已发送至 {len(to_addrs)} 个收件人"
    except Exception as exc:
        return False, f"发送异常：{exc}"


def send_webhook(cfg: dict, title: str, body: str, event: str = "notification") -> tuple[bool, str]:
    """POST JSON 到配置的 Webhook URL。返回 (是否成功, 说明)。

    请求体：{"event", "title", "message", "source": "zy-panel", "time": ISO 8601 UTC}。
    配了密钥时，对原始请求体做 HMAC-SHA256 签名放 X-ZyPanel-Signature 头。
    2xx 视为成功；其余状态码 / 超时 / 连接失败只返回失败，不抛异常（不重试）。
    """
    url = (cfg.get("webhook_url") or "").strip()
    if not url:
        return False, "配置缺失：webhook_url"
    payload = {
        "event": event,
        "title": title,
        "message": body,
        "source": "zy-panel",
        "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    secret = decrypt_webhook_secret(str(cfg.get("webhook_secret") or ""))
    if secret:
        headers["X-ZyPanel-Signature"] = hmac.new(secret.encode(), body_bytes, hashlib.sha256).hexdigest()
    try:
        resp = httpx.post(url, content=body_bytes, headers=headers, timeout=WEBHOOK_TIMEOUT_SEC)
        if 200 <= resp.status_code < 300:
            return True, f"发送成功（HTTP {resp.status_code}）"
        return False, f"Webhook 返回 {resp.status_code}：{resp.text[:200]}"
    except Exception as exc:
        return False, f"发送异常：{exc}"


_SENDERS = {"telegram": send_telegram, "email": send_email, "webhook": send_webhook}


def send_to_one(cfg_obj: models.NotificationConfig, cfg: dict, title: str, body: str, event: str = "notification") -> dict:
    """向单个渠道发送，返回结构化结果。"""
    sender = _SENDERS.get(cfg_obj.type)
    if sender is None:
        result = {"ok": False, "msg": f"不支持的渠道类型：{cfg_obj.type}"}
    else:
        try:
            ok_flag, msg = sender(cfg, title, body, event)
            result = {"ok": ok_flag, "msg": msg}
        except Exception as exc:  # 最后一道防线，保证不抛异常
            log.exception("通知渠道 %s 发送异常", cfg_obj.name)
            result = {"ok": False, "msg": f"未知异常：{exc}"}
    return {"id": cfg_obj.id, "name": cfg_obj.name, "type": cfg_obj.type, **result}


def send_to_all(title: str, body: str, event: str = "notification") -> dict:
    """向所有启用的通知渠道发送。

    event：事件标识，Webhook 请求体原样带出（Telegram/邮件不用）。
    未传时为 "notification"；测试发送用 "test"。
    CDT 类别（NOTIFY_EVENT_CATEGORIES）先查 notify_on_<类别> 开关，
    关了的整类不发（所有渠道一致），返回 skipped=True；其余事件永不拦截。

    返回示例：
    {"sent": 2, "failed": 0,
     "results": [{"id":1,"name":"运维群","type":"telegram","ok":True,"msg":"发送成功"}, ...]}
    """
    if not is_event_enabled(event):
        log.info("通知事件 %s 已被开关关闭，跳过发送：%s", event, title)
        return {"sent": 0, "failed": 0, "results": [], "skipped": True, "event": event}
    results = [send_to_one(obj, cfg, title, body, event) for obj, cfg in _load_enabled()]
    ok_count = sum(1 for r in results if r["ok"])
    return {"sent": ok_count, "failed": len(results) - ok_count, "results": results}
