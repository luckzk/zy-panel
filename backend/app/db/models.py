"""SQLAlchemy 2.0 数据模型（typed 写法）。

表一览：
- users: 登录用户
- tenants: OCI 租户配置（私钥经 Fernet 加密后存 private_key_ciphertext）
- snatch_tasks: 抢机任务（状态机 pending/running/paused/success/failed 落库，支持断点续跑）
- ip_tasks: 换 IP 任务
- dns_records: Cloudflare DNS 记录本地镜像
- notification_configs: 通知渠道配置（Telegram / 邮件等）
- operation_logs: 操作审计日志
- ip_location_cache: IP 归属地缓存（ip-api.com 批量查询结果，TTL 30 天）
- cdt_traffic_samples: CDT 流量定时采样（每租户每轮一池一行）
- cdt_protection: CDT 流量保护（每实例一行：阈值 + 启用开关 + 持久超限标记）
- keepalives: CDT 单机保活（每实例一行：停机即拉起 + 运行窗口）
- shift_groups / shift_members / shift_runs: CDT 联合换班（组 + 成员 + 班次运行记录）
- balance_groups / balance_members / balance_runs: CDT 流量均衡（组 + 成员 + 评估运行记录）
"""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=True)
    mfa_secret: Mapped[str | None] = mapped_column(String(64), nullable=True)  # MFA 预留
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    logs: Mapped[list["OperationLog"]] = relationship(back_populates="user")


class Tenant(Base):
    """云账号配置：OCI 租户 / 阿里云 AK（后续可扩展 AWS/GCP/Azure）。

    provider 决定凭证 schema，凭证统一 Fernet 加密存 credentials_enc。
    """

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128))  # 备注名，如 "东京-账号1"
    # 云厂商：oci / aliyun（默认 oci，老数据）
    provider: Mapped[str] = mapped_column(String(16), default="oci")
    # Fernet 加密的凭证 JSON（各厂商 schema 不同，见 docs/multi-cloud-architecture.md）
    credentials_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ---- 以下为 OCI 老字段，保留兼容（新租户走 credentials_enc） ----
    tenancy_ocid: Mapped[str] = mapped_column(String(255))
    user_ocid: Mapped[str] = mapped_column(String(255))
    fingerprint: Mapped[str] = mapped_column(String(64))
    region: Mapped[str] = mapped_column(String(64), default="ap-tokyo-1")
    # 私钥 PEM 经 Fernet 加密后的密文，绝不存明文
    private_key_ciphertext: Mapped[str] = mapped_column(Text)
    proxy: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 连通性测试状态（持久化，避免刷新后丢失）
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    test_status: Mapped[str] = mapped_column(String(16), default="")  # success / failed
    # 账号类型（OCI 无 API 可查，手动标记）：free 免费 / paid 付费
    account_type: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    snatch_tasks: Mapped[list["SnatchTask"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    aliyun_spot_tasks: Mapped[list["AliyunSpotTask"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


class SnatchTask(Base):
    """抢机任务：后台常驻轮询直到创建成功，状态落库支持断点续跑。"""

    __tablename__ = "snatch_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    shape: Mapped[str] = mapped_column(String(128), default="VM.Standard.A1.Flex")
    compartment_id: Mapped[str] = mapped_column(String(255), default="")
    image_id: Mapped[str] = mapped_column(String(255), default="")
    boot_volume_id: Mapped[str] = mapped_column(String(255), default="")  # 从现有引导卷抢机（与 image_id 二选一）
    boot_volume_size_in_gbs: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 镜像模式自定义引导卷大小（直接创建回落抢机时保留）
    subnet_id: Mapped[str] = mapped_column(String(255), default="")
    availability_domain: Mapped[str] = mapped_column(String(128), default="")
    availability_domains: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON 数组，多 AD 轮询抢机
    # Flex 机型配置（A1.Flex 等必须指定）
    ocpus: Mapped[float | None] = mapped_column(Float, nullable=True)
    memory_in_gbs: Mapped[float | None] = mapped_column(Float, nullable=True)
    display_name: Mapped[str] = mapped_column(String(255), default="")
    assign_public_ip: Mapped[bool] = mapped_column(Boolean, default=True)
    ssh_public_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 状态机：pending / running / paused / success / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    interval_sec: Mapped[int] = mapped_column(Integer, default=15)  # 轮询间隔
    max_attempts: Mapped[int] = mapped_column(Integer, default=0)  # 0 = 不限
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    recent_logs: Mapped[str | None] = mapped_column(Text, nullable=True)  # 最近尝试日志 JSON 数组（最多 20 条）
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_instance_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    tenant: Mapped["Tenant"] = relationship(back_populates="snatch_tasks")


class AliyunSpotTask(Base):
    """阿里云抢占式实例任务：后台轮询创建抢占式实例直到成功（对标 OCI 抢机）。"""

    __tablename__ = "aliyun_spot_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    region_id: Mapped[str] = mapped_column(String(64), default="")
    zone_id: Mapped[str] = mapped_column(String(64), default="")
    instance_type: Mapped[str] = mapped_column(String(64), default="")
    image_id: Mapped[str] = mapped_column(String(64), default="")
    vswitch_id: Mapped[str] = mapped_column(String(64), default="")
    security_group_id: Mapped[str] = mapped_column(String(64), default="")
    spot_strategy: Mapped[str] = mapped_column(String(32), default="SpotWithPriceLimit")  # SpotWithPriceLimit / SpotAsPriceGo
    spot_price_limit: Mapped[str | None] = mapped_column(String(32), nullable=True)  # 最高出价（美元/小时）
    system_disk_category: Mapped[str] = mapped_column(String(32), default="cloud_essd")
    system_disk_size: Mapped[int] = mapped_column(Integer, default=40)
    bandwidth_out: Mapped[int] = mapped_column(Integer, default=5)
    instance_name: Mapped[str] = mapped_column(String(128), default="panel-spot")
    # 状态机：pending / running / paused / success / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    interval_sec: Mapped[int] = mapped_column(Integer, default=60)
    max_attempts: Mapped[int] = mapped_column(Integer, default=0)  # 0 = 不限
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    recent_logs: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_instance_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    tenant: Mapped["Tenant"] = relationship(back_populates="aliyun_spot_tasks")


class ScheduledTask(Base):
    """定时任务：cron 表达式驱动的实例电源操作 / 换 IP。"""

    __tablename__ = "scheduled_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    task_type: Mapped[str] = mapped_column(String(32))  # power_on / power_off / reboot / change_ip
    instance_id: Mapped[str] = mapped_column(String(255))
    cron_expr: Mapped[str] = mapped_column(String(64))  # 标准 5 段 cron
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # success / failed
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class IpTask(Base):
    """换 IP 任务：按 CIDR 偏好更换实例公网 IP，可联动更新 DNS。"""

    __tablename__ = "ip_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    instance_id: Mapped[str] = mapped_column(String(255))
    preferred_cidrs: Mapped[str] = mapped_column(Text, default="[]")  # JSON 数组字符串
    update_dns: Mapped[bool] = mapped_column(Boolean, default=False)
    # 状态机：pending / running / success / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    old_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, default=3)  # CIDR 偏好未命中时的重换次数
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dns_updated: Mapped[bool] = mapped_column(Boolean, default=False)  # DNS 联动是否完成
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class DnsRecord(Base):
    """Cloudflare DNS 记录本地镜像。"""

    __tablename__ = "dns_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    zone_name: Mapped[str] = mapped_column(String(255))  # 如 example.com
    name: Mapped[str] = mapped_column(String(255))  # 如 www.example.com
    type: Mapped[str] = mapped_column(String(16), default="A")
    content: Mapped[str] = mapped_column(String(255))
    ttl: Mapped[int] = mapped_column(Integer, default=1)  # 1 = 自动
    proxied: Mapped[bool] = mapped_column(Boolean, default=False)
    cf_record_id: Mapped[str | None] = mapped_column(String(128), nullable=True)  # Cloudflare 侧 ID
    # ---- CDT DDNS 绑定（Batch 4）----
    # target_kind：'' 未绑定 / 'server' 保活实例 / 'group' 换班组 / 'balance' 均衡组。
    # 组尚未落地（Batch 5/6），目前只能建 'server' 绑定，但模型已预留四种。
    # 绑定必须显式指定（无默认记录兜底）；一目标可挂多条记录，一记录只属于一个目标。
    target_kind: Mapped[str] = mapped_column(String(16), default="")
    target_id: Mapped[str] = mapped_column(String(255), default="")  # 实例 ID / 组 ID
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 目标所属租户
    # DDNS 同步状态：last_ip 是上次真正写到 Cloudflare 的 IP；last_at 是上次真正
    # 改写记录的时间——IP 没变时不刷新（否则界面永远显示“刚刚”）。
    last_ip: Mapped[str] = mapped_column(String(64), default="")
    last_status: Mapped[str] = mapped_column(String(32), default="")  # ''/synced/skipped/failed/disabled
    last_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 失败冷却计时
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class NotificationConfig(Base):
    """通知渠道配置：telegram / email / webhook，config_json 存渠道参数
    （webhook_secret 经 Fernet 加密；bot_token / smtp_pass 仅输出时脱敏）。"""

    __tablename__ = "notification_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(32))  # telegram / email
    name: Mapped[str] = mapped_column(String(128), default="")
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SystemSetting(Base):
    """系统键值配置：Cloudflare API Token 等。secret 置 1 时 value 经 Fernet 加密存储。"""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class OperationLog(Base):
    """操作审计日志：记录关键操作的 who / what / when。"""

    __tablename__ = "operation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(128))  # 如 snatch.start / instance.terminate
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    user: Mapped["User | None"] = relationship(back_populates="logs")


class IpLocationCache(Base):
    """IP 归属地缓存：ip-api.com 批量查询结果，TTL 30 天，过期后重新查询。"""

    __tablename__ = "ip_location_cache"

    ip: Mapped[str] = mapped_column(String(64), primary_key=True)
    country: Mapped[str | None] = mapped_column(String(128), nullable=True)
    city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    isp: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class ConsoleConnection(Base):
    """串行控制台连接：OCI Instance Console Connection，私钥 Fernet 加密存储。"""
    __tablename__ = "console_connections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    instance_id: Mapped[str] = mapped_column(String(255), nullable=False)
    instance_name: Mapped[str] = mapped_column(String(255), default="")
    connection_ocid: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    region: Mapped[str] = mapped_column(String(64), default="")
    private_key_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(32), default="CREATING")  # CREATING/ACTIVE/FAILED
    error: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CdtTrafficSample(Base):
    """CDT 流量采样：定时任务每轮为每个阿里云租户记一池一行。

    pool：china（中国内地 20 GB/月）/ international（非中国内地 200 GB/月）。
    used_gb 为 None 表示读数不可用（接口无明细/权限不足等），绝不写 0 冒充——
    0 的含义是“本月没跑流量”，会把后续的流量保护悄悄关掉。
    """

    __tablename__ = "cdt_traffic_samples"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    pool: Mapped[str] = mapped_column(String(16), default="international")  # china / international
    used_gb: Mapped[float | None] = mapped_column(Float, nullable=True)
    quota_gb: Mapped[float] = mapped_column(Float, default=200.0)
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    error_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)  # permission / api / config / no_data
    sampled_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CdtProtection(Base):
    """CDT 流量保护：每实例一行，阈值 + 持久超限标记。

    threshold_gb 为 None 表示用默认阈值（配额的 90%）；enabled 关掉则该实例
    不参与保护判定。over_limit 是持久标记（重启不丢）：超限停机后置位，
    流量回落到阈值以下才清除；置位期间 worker 不再重复下发停机指令。
    流量是账号级（同池共享），阈值是每实例各配各的，判定时都拿账号当月累计用量比。
    """

    __tablename__ = "cdt_protection"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    instance_id: Mapped[str] = mapped_column(String(255), index=True)
    instance_name: Mapped[str] = mapped_column(String(255), default="")
    threshold_gb: Mapped[float | None] = mapped_column(Float, nullable=True)  # None = 默认 90% 配额
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    over_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    over_limit_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_gb: Mapped[float | None] = mapped_column(Float, nullable=True)  # 上次判定用的流量值
    last_stop_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)  # 实际生效的停机模式
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("tenant_id", "instance_id"),)


class ShiftGroup(Base):
    """CDT 联合换班组：一组实例按排班轮流当班（先开当班、确认 Running 再停旧当班）。

    rotation_mode：'hours' 一天一轮按工时累加（anchor_at 为轮换原点）/
    'timetable' 一天一轮按固定时刻表（成员 start_time 划分全天）/
    'monthly' 一月一轮按天数（成员 days 从当月 1 号依次铺开）。
    anchor_at：轮换原点（unix 秒），是排班唯一的持久化状态；手动换班在 hours
    模式下 = 平移 anchor_at，timetable/monthly 模式下 anchor 不起作用，手动换班
    改写当前班次的 run 覆盖（manual）。全部时刻按上海时区算（与计费月口径一致）。
    breaker：熔断标记——组内无可用成员时置位并通知一次，人工重置前不再尝试换班。
    """

    __tablename__ = "shift_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    rotation_mode: Mapped[str] = mapped_column(String(16), default="hours")  # hours / timetable / monthly
    anchor_at: Mapped[int | None] = mapped_column(Integer, nullable=True)  # unix 秒，None = 创建时间
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    breaker: Mapped[bool] = mapped_column(Boolean, default=False)
    breaker_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    breaker_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    members: Mapped[list["ShiftMember"]] = relationship(
        back_populates="group", cascade="all, delete-orphan")
    runs: Mapped[list["ShiftRun"]] = relationship(
        back_populates="group", cascade="all, delete-orphan")


class ShiftMember(Base):
    """联合换班组成员：一台实例在组里的排班凭据。

    hours：hours 模式下该成员每班的工时（小时，须 > 0 才参与轮换）；
    days：monthly 模式下该成员每轮的天数（须 > 0 才参与轮换）；
    start_time：timetable 模式下该成员的上班时刻（HH:MM，组内须唯一）。
    position：组内顺序（轮换按此顺序循环）。enabled 关掉即退出轮换。
    一台实例最多只属于一个流程（保活 / 一个换班组 / 一个均衡组），由
    cdt_keepalive_service.instance_in_group 与建成员时的校验共同保证。
    """

    __tablename__ = "shift_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("shift_groups.id", ondelete="CASCADE"), index=True)
    instance_id: Mapped[str] = mapped_column(String(255), index=True)
    instance_name: Mapped[str] = mapped_column(String(255), default="")
    region_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 实例所在地域（建成员时所选地域，换班引擎按此地域查/操作实例）
    hours: Mapped[float] = mapped_column(Float, default=12.0)
    days: Mapped[int] = mapped_column(Integer, default=10)
    start_time: Mapped[str | None] = mapped_column(String(5), nullable=True)  # HH:MM
    position: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    group: Mapped["ShiftGroup"] = relationship(back_populates="members")

    __table_args__ = (UniqueConstraint("group_id", "instance_id"),)


class ShiftRun(Base):
    """联合换班班次运行记录：(group_id, slot) 复合键，slot 是班次开始时间戳（unix 秒）。

    scheduled_instance_id：时钟排班算出的当班；duty_instance_id：实际当班
    （故障转移/手动换班时覆盖，等于 scheduled 时表示无覆盖）。
    phase：pending（待开始）/ switching（换班进行中：已开新当班、等 Running 再停旧当班）
    / settled（已结算：新当班 Running、旧当班已停、DDNS 已同步）
    / failover（本班次发生过故障转移）/ manual（本班次发生过手动换班）
    / breaker（本班次触发熔断）/ error（异常收尾）。
    start_attempts / first_attempt_at：本班次对当班实例的开机尝试计数与首试时间，
    判死双条件（3 次 + 180 秒）就靠它；duty_day：一月一轮的代班复位用
    （组时区的自然日，跨日且转移原因是 stall 且非手动时清掉代班）。
    """

    __tablename__ = "shift_runs"

    group_id: Mapped[int] = mapped_column(ForeignKey("shift_groups.id", ondelete="CASCADE"), primary_key=True)
    slot: Mapped[int] = mapped_column(Integer, primary_key=True)  # 班次开始时间戳（unix 秒）
    scheduled_instance_id: Mapped[str] = mapped_column(String(255), default="")
    duty_instance_id: Mapped[str] = mapped_column(String(255), default="")
    phase: Mapped[str] = mapped_column(String(16), default="switching")
    failover: Mapped[bool] = mapped_column(Boolean, default=False)
    failover_from: Mapped[str] = mapped_column(String(255), default="")
    failover_reason: Mapped[str] = mapped_column(String(16), default="")  # stall / traffic
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    start_attempts: Mapped[int] = mapped_column(Integer, default=0)
    first_attempt_at: Mapped[int | None] = mapped_column(Integer, nullable=True)  # unix 秒
    awaiting_since: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 进入 STARTING 的时间（unix 秒）
    dead_instances: Mapped[str] = mapped_column(Text, default="[]")  # 本班次已判死的实例 ID（JSON 数组）
    started_at: Mapped[int] = mapped_column(Integer, default=0)  # 班次处理开始时间（unix 秒）
    ended_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duty_day: Mapped[str] = mapped_column(String(10), default="")  # YYYY-MM-DD（组时区）
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    group: Mapped["ShiftGroup"] = relationship(back_populates="runs")


class BalanceGroup(Base):
    """CDT 流量均衡组：组内同一时间只跑一台，按各台当月已用流量差值轮换。

    tenant_id 是组归属租户（列表/审计用）；成员各自带 tenant_id——CDT 流量是
    账号级（同账号两台读同一个数），均衡组内一账号只能有一台，成员的流量
    就是它所属账号的池流量。eval_period_hours 评估周期（1/3/6/12/24，整点
    评估）；diff_threshold_gb 差值阈值（默认 10 GB，跑着的比最低的超出这么多
    才换）；min_duty_minutes 固定 30 分钟（参考实现：刚拉起的机器至少跑满
    30 分钟才允许换走，API 不开放改这个值）。running_instance_id /
    running_since 是引擎维护的当前在跑成员及起跑时间（min_duty 就靠它算）。
    exhausted：组内无可用成员时置位并通知一次，每小时复查一次，人工重置。
    """

    __tablename__ = "balance_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    eval_period_hours: Mapped[int] = mapped_column(Integer, default=6)  # 1 / 3 / 6 / 12 / 24
    diff_threshold_gb: Mapped[float] = mapped_column(Float, default=10.0)
    min_duty_minutes: Mapped[int] = mapped_column(Integer, default=30)  # 固定 30 分钟
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    exhausted: Mapped[bool] = mapped_column(Boolean, default=False)
    exhausted_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    exhausted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_eval_slot: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 上次评估的整点边界（unix 秒）
    running_instance_id: Mapped[str] = mapped_column(String(255), default="")
    running_since: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 当前在跑成员的起跑时间（unix 秒）
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    members: Mapped[list["BalanceMember"]] = relationship(
        back_populates="group", cascade="all, delete-orphan")
    runs: Mapped[list["BalanceRun"]] = relationship(
        back_populates="group", cascade="all, delete-orphan")


class BalanceMember(Base):
    """流量均衡组成员：一台实例 + 它所属的阿里云账号。

    tenant_id 必须存下来：流量是账号级的，成员的“已用流量”就是它所属账号
    的池流量；电源操作也要走它自己的 provider。一台实例最多只属于一个流程
    （保活 / 一个换班组 / 一个均衡组），由 instance_in_group 与建成员时的
    校验共同保证；同一组内一账号只能有一台（两台同账号读同一个数，轮换没意义）。
    off_duty_action 是“下班后”设置：'stop'（默认）被换下来后停机，
    'keep_running' 被换下来后保持运行、不动它。只在切换收尾/多台在跑纠正时
    生效；流量保护超限停机不受此设置影响（保护最高优先级，照停）。
    """

    __tablename__ = "balance_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("balance_groups.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    instance_id: Mapped[str] = mapped_column(String(255), index=True)
    instance_name: Mapped[str] = mapped_column(String(255), default="")
    region_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 实例所在地域（加成员时所选地域，均衡引擎按此地域查/操作实例）
    position: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    off_duty_action: Mapped[str] = mapped_column(String(16), default="stop")  # stop 停机 / keep_running 保持运行
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    group: Mapped["BalanceGroup"] = relationship(back_populates="members")

    __table_args__ = (UniqueConstraint("group_id", "instance_id"),)


class BalanceRun(Base):
    """流量均衡评估运行记录：(group_id, slot) 复合键，slot 是评估整点边界（unix 秒）。

    running_instance_id：本轮评估开始时在跑的成员；target_instance_id：本轮
    要换成的目标成员（无切换时为空）。phase：evaluated（已评估，无切换）/
    switching（切换进行中：已开目标、等 Running 再停旧的）/ settled（已结算：
    目标已 Running、旧的已停、DDNS 已同步）/ exhausted（本轮无可用成员）/
    skipped（本轮跳过：无流量读数 / 未到评估点等）/ error（切换失败放弃）。
    start_attempts：本轮对目标的开机尝试次数，满 3 次放弃切换、下一评估点重试。
    """

    __tablename__ = "balance_runs"

    group_id: Mapped[int] = mapped_column(ForeignKey("balance_groups.id", ondelete="CASCADE"), primary_key=True)
    slot: Mapped[int] = mapped_column(Integer, primary_key=True)  # 评估整点边界（unix 秒）
    running_instance_id: Mapped[str] = mapped_column(String(255), default="")
    target_instance_id: Mapped[str] = mapped_column(String(255), default="")
    phase: Mapped[str] = mapped_column(String(16), default="evaluated")
    start_attempts: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[int] = mapped_column(Integer, default=0)  # 本轮评估开始时间（unix 秒）
    ended_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    group: Mapped["BalanceGroup"] = relationship(back_populates="runs")


class Keepalive(Base):
    """CDT 单机保活：每实例一行，停机即拉起，可限运行窗口。

    运行窗口：start_time/end_time（每天 HH:MM，可跨天）与 start_day/end_day
    （每月几号到几号）取交集，都空 = 不限。窗口外主动停机且不通知，窗口内恢复。
    window_paused：当前是否因窗口外而暂停（持久化，重启不丢）。
    pending_recovery：本轮保活已下发过开机、等实例 Running 后补发一次“抢占恢复”
    通知；窗口恢复那次开机是安静的，不置此位。start_attempts：本轮下行期累计
    尝试开机次数（只在首试写审计，之后只累加不刷屏）。
    last_status/last_action/last_error：上次巡检看到的状态与动作，供页面展示。
    """

    __tablename__ = "keepalives"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    instance_id: Mapped[str] = mapped_column(String(255), index=True)
    instance_name: Mapped[str] = mapped_column(String(255), default="")
    region_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 实例所在地域（创建时所选地域，保活巡检按此地域查/操作实例）
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    start_time: Mapped[str | None] = mapped_column(String(5), nullable=True)  # HH:MM
    end_time: Mapped[str | None] = mapped_column(String(5), nullable=True)  # HH:MM
    start_day: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1-31
    end_day: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1-31
    window_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_recovery: Mapped[bool] = mapped_column(Boolean, default=False)
    start_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_action_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("tenant_id", "instance_id"),)
