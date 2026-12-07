"""阿里云 Provider：基于 aliyun-python-sdk-*（旧版 SDK，生态成熟）。"""
from __future__ import annotations

import json
import logging

from aliyunsdkcore.client import AcsClient
from aliyunsdkcore.request import CommonRequest

from .. import register
from ..base import (
    Capability,
    CloudInstance,
    CloudProvider,
    CloudRegion,
    CloudSecurityGroup,
    PowerAction,
    ProviderError,
    ProviderStatus,
)

log = logging.getLogger(__name__)

# ECS 实例状态 -> 归一化状态
STATUS_MAP = {
    "Pending": ProviderStatus.PENDING,
    "Running": ProviderStatus.RUNNING,
    "Starting": ProviderStatus.STARTING,
    "Stopping": ProviderStatus.STOPPING,
    "Stopped": ProviderStatus.STOPPED,
}

# ---------------- CDT 流量 ----------------
# CDT 免费额度按账号分两个池：中国内地 20 GB/月、非中国内地（含中国香港）200 GB/月。
# 流量是账号级不是实例级：同池全部地域的用量合并累计，只取本机地域会漏算。
CDT_DOMAIN = "cdt.aliyuncs.com"
CDT_VERSION = "2021-08-13"
CDT_REGION = "cn-hongkong"  # CDT 接口地域固定香港
CDT_POOL_CHINA = "china"
CDT_POOL_INTERNATIONAL = "international"
CDT_POOL_QUOTAS = {CDT_POOL_CHINA: 20.0, CDT_POOL_INTERNATIONAL: 200.0}
CDT_POOL_LABELS = {CDT_POOL_CHINA: "中国内地", CDT_POOL_INTERNATIONAL: "非中国内地（含香港）"}
_CDT_MAX_PAGES = 5
_CDT_PERMISSION_HINTS = ("403", "Forbidden", "NoPermission", "AccessDenied", "Unauthorized", "not authorized", "无权限", "没有权限")


def cdt_pool_of(region_id: str | None) -> str:
    """地域所属的 CDT 流量包。判定连可用区后缀一起认（cn-hongkong-b 也归海外）；
    拿不准时宁可判成海外，否则配额从 200 掉到 20 会误判超限。"""
    region = (region_id or "").strip()
    if region.startswith("cn-hongkong"):
        return CDT_POOL_INTERNATIONAL
    if region.startswith("cn-"):
        return CDT_POOL_CHINA
    return CDT_POOL_INTERNATIONAL


def _classify_cdt_error(msg: str) -> str:
    """CDT 错误分类：permission（缺 AliyunCDTReadOnlyAccess 等）/ api。"""
    if any(h in msg for h in _CDT_PERMISSION_HINTS):
        return "permission"
    return "api"


def _text(v) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return ""


# ---------------- ImportImage（导入镜像）----------------
# 参数名/枚举以阿里云官方 ImportImage 文档为准（ECS 2014-05-26）：
# https://www.alibabacloud.com/help/zh/ecs/developer-reference/api-ecs-2014-05-26-importimage
IMAGE_IMPORT_DEFAULT_ROLE = "AliyunECSImageImportDefaultRole"
IMAGE_IMPORT_FORMATS = ("RAW", "VHD", "QCOW2", "VMDK")
IMAGE_IMPORT_ARCHITECTURES = ("i386", "x86_64", "arm64")
IMAGE_IMPORT_OS_TYPES = ("linux", "windows")
IMAGE_IMPORT_PLATFORMS = (
    "Aliyun", "Anolis", "CentOS", "Ubuntu", "CoreOS", "SUSE", "Debian",
    "OpenSUSE", "FreeBSD", "RedHat", "Kylin", "UOS", "Fedora",
    "Fedora CoreOS", "CentOS Stream", "AlmaLinux", "Rocky Linux", "Gentoo",
    "Customized Linux", "Others Linux", "Windows Server 2022",
    "Windows Server 2019", "Windows Server 2016", "Windows Server 2012",
    "Windows Server 2008", "Windows Server 2003", "Other Windows",
)
# 角色未授权的典型错误码（官方文档接口说明 + 错误码表；注意官方表里
# NoSetRoletoECSServiceAcount 少一个 c，两种拼写都认）
_IMAGE_IMPORT_ROLE_HINTS = (
    "NoSetRoletoECSServiceAccount", "NoSetRoletoECSServiceAcount",
    "InvalidOperation.CloudBoxImageImportRoleRequired",
)


def build_import_image_params(*, region_id: str, image_name: str, oss_bucket: str,
                              oss_object: str, image_format: str = "QCOW2",
                              platform: str = "Others Linux",
                              architecture: str = "x86_64", os_type: str = "linux",
                              disk_image_size: int | None = None,
                              role_name: str | None = None) -> dict:
    """组装 ImportImage 请求参数（纯函数，便于单测）。校验失败抛 ProviderError(3002)。"""
    fmt = (image_format or "").strip().upper()
    if fmt not in IMAGE_IMPORT_FORMATS:
        raise ProviderError(3002, f"镜像格式须为 {'/'.join(IMAGE_IMPORT_FORMATS)} 之一，收到：{image_format!r}", 400)
    arch = (architecture or "").strip()
    if arch not in IMAGE_IMPORT_ARCHITECTURES:
        raise ProviderError(3002, f"架构须为 {'/'.join(IMAGE_IMPORT_ARCHITECTURES)} 之一，收到：{architecture!r}", 400)
    ost = (os_type or "").strip().lower()
    if ost not in IMAGE_IMPORT_OS_TYPES:
        raise ProviderError(3002, f"系统类型须为 linux 或 windows，收到：{os_type!r}", 400)
    plat = (platform or "").strip()
    if plat not in IMAGE_IMPORT_PLATFORMS:
        raise ProviderError(3002, f"平台不在阿里云支持列表内：{platform!r}", 400)
    if disk_image_size is not None and not (1 <= int(disk_image_size) <= 2048):
        raise ProviderError(3002, "磁盘大小（GiB）须在 1~2048 之间", 400)
    params: dict = {
        "RegionId": region_id,
        "ImageName": image_name,
        "Platform": plat,
        "Architecture": arch,
        "OSType": ost,
        "RoleName": (role_name or "").strip() or IMAGE_IMPORT_DEFAULT_ROLE,
        "DiskDeviceMapping.1.Format": fmt,
        "DiskDeviceMapping.1.OSSBucket": oss_bucket,
        "DiskDeviceMapping.1.OSSObject": oss_object,
    }
    if disk_image_size is not None:
        params["DiskDeviceMapping.1.DiskImageSize"] = int(disk_image_size)
    return params


class AliyunProvider(CloudProvider):
    provider_id = "aliyun"
    display_name = "阿里云"
    capabilities = {
        Capability.INSTANCES,
        Capability.VOLUMES,
        Capability.SECURITY_GROUPS,
        Capability.IMAGES,
        Capability.MONITORING,
        Capability.SNAPSHOTS,
        Capability.EIP,
        Capability.SPOT,  # 抢占式实例
        Capability.RAM,  # RAM 子用户管理
        Capability.VPC,  # VPC / 交换机
        Capability.OSS,  # 对象存储
        Capability.RDS,  # RDS 数据库
        Capability.CDT,  # CDT 流量
    }

    # ---------------- 客户端 ----------------
    def _client(self, region_id: str | None = None) -> tuple[AcsClient, str]:
        ak = self.credentials.get("access_key_id", "")
        sk = self.credentials.get("access_key_secret", "")
        region = region_id or self.credentials.get("region_id") or "cn-hangzhou"
        if not ak or not sk:
            raise ProviderError(3101, "阿里云 AK/SK 未配置", 502)
        return AcsClient(ak, sk, region), region

    def _do(self, client_region: tuple[AcsClient, str], action: str, params: dict | None = None,
            version: str = "2014-05-26", product: str = "Ecs",
            method: str = "POST") -> dict:
        """通用 RPC 调用，返回解析后的 dict。"""
        client, default_region = client_region
        req = CommonRequest()
        # 跨 region 时用目标 region 的 endpoint
        region = (params or {}).pop("_region", None) or default_region
        req.set_domain(f"{product.lower()}.{region}.aliyuncs.com")
        req.set_version(version)
        req.set_action_name(action)
        req.set_method(method)
        req.set_protocol_type("https")
        req.set_accept_format("json")
        for k, v in (params or {}).items():
            if v is not None:
                req.add_query_param(k, str(v))
        try:
            raw = client.do_action_with_exception(req)
        except Exception as exc:
            # 500 字：保住阿里云错误码 + 原文案（如 ImportImage 角色未授权），别截掉关键信息
            raise ProviderError(3104, f"阿里云 API 调用失败 [{action}]：{str(exc)[:500]}", 502)
        try:
            return json.loads(_text(raw))
        except ValueError as exc:
            raise ProviderError(3104, f"阿里云 API 返回解析失败 [{action}]：{exc}", 502)

    def _ecs(self, action: str, params: dict | None = None, region: str | None = None) -> dict:
        client = self._client(region or self.credentials.get("region_id"))
        p = dict(params or {})
        if region:
            p["_region"] = region
        return self._do(client, action, p, version="2014-05-26", product="Ecs")

    # ---------------- 基础能力 ----------------
    def test_connection(self) -> dict:
        try:
            resp = self._ecs("DescribeRegions", {})
            n = len(resp.get("Regions", {}).get("Region", []))
            return {"ok": True, "detail": f"DescribeRegions 成功，可见地域 {n} 个"}
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"阿里云连通性测试失败：{str(exc)[:200]}", 502)

    def list_regions(self) -> list[CloudRegion]:
        resp = self._ecs("DescribeRegions", {})
        out = []
        for r in resp.get("Regions", {}).get("Region", []):
            rid = r.get("RegionId", "")
            out.append(CloudRegion(id=rid, name=r.get("LocalName") or rid, provider="aliyun"))
        return out

    # ---------------- 实例 ----------------
    @staticmethod
    def _to_instance(it: dict) -> CloudInstance:
        nets = it.get("PublicIpAddress") or {}
        pub_ips = nets.get("IpAddress") or []
        priv_nets = it.get("InnerIpAddress") or {}
        priv_ips = priv_nets.get("IpAddress") or []
        # 新版返回里也可能直接有字段
        pub = (pub_ips[0] if pub_ips else None) or it.get("EipAddress", {}).get("IpAddress")
        vpc = it.get("VpcAttributes") or {}
        # 私网 IP：经典网络走 InnerIpAddress；VPC 实例走 VpcAttributes，
        # 其 PrivateIpAddress 是 {"IpAddress": [...]} 字典（不是字符串），
        # 直接取会把整个字典塞进 private_ip，前端 str() 判非字符串显示 '-'。
        vpc_priv = vpc.get("PrivateIpAddress")
        if isinstance(vpc_priv, dict):
            vpc_priv = (vpc_priv.get("IpAddress") or [None])[0]
        elif isinstance(vpc_priv, list):
            vpc_priv = vpc_priv[0] if vpc_priv else None
            if isinstance(vpc_priv, dict):
                vpc_priv = (vpc_priv.get("IpAddress") or [None])[0]
        priv = (priv_ips[0] if priv_ips else None) or vpc_priv
        sys_disk = it.get("SystemDisk") or {}
        disk_size = sys_disk.get("Size")
        return CloudInstance(
            id=it.get("InstanceId", ""),
            name=it.get("InstanceName") or it.get("InstanceId", ""),
            provider="aliyun",
            region=it.get("RegionId", ""),
            zone=it.get("ZoneId", ""),
            status=STATUS_MAP.get(it.get("Status", ""), ProviderStatus.UNKNOWN),
            spec=it.get("InstanceType", ""),
            cpu=it.get("Cpu"),
            memory_gb=(it.get("Memory") / 1024) if it.get("Memory") else None,
            disk_gb=disk_size if isinstance(disk_size, (int, float)) else None,
            public_ip=pub,
            private_ip=priv,
            created_at=it.get("CreationTime"),
            tags={t.get("TagKey"): t.get("TagValue") for t in it.get("Tags", {}).get("Tag", [])},
            raw={**it, "_vpc_id": vpc.get("VpcId"), "_vswitch_id": vpc.get("VSwitchId")},
        )

    def list_instances(self, region_id: str | None = None) -> list[CloudInstance]:
        self.require(Capability.INSTANCES)
        region = region_id or self.credentials.get("region_id") or ""
        items: list[dict] = []
        page, size = 1, 50
        while True:
            resp = self._ecs("DescribeInstances", {
                "RegionId": region, "PageNumber": page, "PageSize": size,
            }, region=region)
            batch = resp.get("Instances", {}).get("Instance", [])
            items.extend(batch)
            total = int(resp.get("TotalCount", 0))
            if page * size >= total or not batch:
                break
            page += 1
        return [self._to_instance(it) for it in items]

    def get_instance(self, instance_id: str, region_id: str | None = None) -> CloudInstance:
        self.require(Capability.INSTANCES)
        # 实例详情必须查实例所在的地域：列表页可切换地域，详情不传地域时
        # 若只用租户默认地域查，非默认地域的实例会返回空（3404 实例不存在）。
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._ecs("DescribeInstances", {
            "RegionId": region, "InstanceIds": f'["{instance_id}"]',
        }, region=region)
        batch = resp.get("Instances", {}).get("Instance", [])
        if not batch:
            raise ProviderError(3404, f"实例不存在：{instance_id}", 404)
        return self._to_instance(batch[0])

    def power_instance(self, instance_id: str, action: PowerAction, region_id: str | None = None) -> None:
        self.require(Capability.INSTANCES)
        # 电源操作与详情同理：必须发到实例所在的地域，否则实例不存在。
        region = region_id or self.credentials.get("region_id") or ""
        mapping = {
            PowerAction.START: "StartInstance",
            PowerAction.STOP: "StopInstance",
            PowerAction.REBOOT: "RebootInstance",
        }
        params: dict = {"RegionId": region, "InstanceId": instance_id}
        if action == PowerAction.STOP:
            params["StoppedMode"] = "StopCharging"  # 停机不收费（按量实例）
        self._ecs(mapping[action], params, region=region)

    def stop_instance_with_fallback(self, instance_id: str, region_id: str | None = None) -> str:
        """流量保护等自动化停机用：节省停机优先，失败退化普通停机。

        本地盘 / 包年包月等规格不支持节省停机，硬发会直接报错把流程卡死，
        退化成普通停机至少能停下来。返回实际生效的模式（StopCharging / Stop）。
        region_id 不传时用租户默认地域。
        """
        self.require(Capability.INSTANCES)
        region = region_id or self.credentials.get("region_id") or ""
        try:
            self._ecs("StopInstance",
                      {"RegionId": region, "InstanceId": instance_id, "StoppedMode": "StopCharging"},
                      region=region)
            return "StopCharging"
        except ProviderError:
            log.warning("节省停机失败，退化为普通停机 instance_id=%s", instance_id)
            self._ecs("StopInstance",
                      {"RegionId": region, "InstanceId": instance_id, "StoppedMode": "Stop"},
                      region=region)
            return "Stop"

    # ---------------- 镜像管理 ----------------
    def list_images(self, region_id: str | None = None) -> list[dict]:
        self.require(Capability.IMAGES)
        region = region_id or self.credentials.get("region_id") or ""
        items: list[dict] = []
        page, size = 1, 50
        while True:
            resp = self._ecs("DescribeImages", {
                "RegionId": region, "ImageOwnerAlias": "self",
                "PageNumber": page, "PageSize": size,
            }, region=region)
            batch = resp.get("Images", {}).get("Image", [])
            items.extend(batch)
            total = int(resp.get("TotalCount", 0))
            if page * size >= total or not batch:
                break
            page += 1
        out = []
        for im in items:
            out.append({
                "id": im.get("ImageId", ""),
                "name": im.get("ImageName") or im.get("ImageId", ""),
                "os_name": im.get("OSName", ""),
                "os_type": im.get("OSType", ""),
                "architecture": im.get("Architecture", ""),
                "size_gb": im.get("Size"),
                "status": im.get("Status", ""),
                "created_at": im.get("CreationTime", ""),
                "description": im.get("Description", ""),
            })
        return out

    def list_public_images(self, os_type: str = "linux", region_id: str | None = None) -> list[dict]:
        """公共镜像（用于创建实例/抢占式任务时选择）。"""
        region = region_id or self.credentials.get("region_id") or ""
        items: list[dict] = []
        page, size = 1, 50
        while True:
            resp = self._ecs("DescribeImages", {
                "RegionId": region, "ImageOwnerAlias": "system",
                "OSType": os_type, "PageNumber": page, "PageSize": size,
            }, region=region)
            batch = resp.get("Images", {}).get("Image", [])
            items.extend(batch)
            total = int(resp.get("TotalCount", 0))
            if page * size >= total or not batch or page >= 4:  # 公共镜像太多，只取前 200
                break
            page += 1
        out = []
        for im in items:
            out.append({
                "id": im.get("ImageId", ""),
                "name": im.get("ImageName") or im.get("ImageId", ""),
                "os_name": im.get("OSName", ""),
                "architecture": im.get("Architecture", ""),
                "size_gb": im.get("Size"),
            })
        return out

    def create_image(self, instance_id: str | None = None, snapshot_id: str | None = None,
                     name: str = "", description: str = "", region_id: str | None = None) -> dict:
        self.require(Capability.IMAGES)
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {"RegionId": region, "ImageName": name or f"panel-image-{instance_id or snapshot_id}"}
        if description:
            params["Description"] = description
        if instance_id:
            params["InstanceId"] = instance_id
        elif snapshot_id:
            params["SnapshotId"] = snapshot_id
        else:
            raise ProviderError(3400, "必须指定 instance_id 或 snapshot_id")
        resp = self._ecs("CreateImage", params, region=region)
        return {"image_id": resp.get("ImageId", "")}

    def delete_image(self, image_id: str, region_id: str | None = None) -> None:
        self.require(Capability.IMAGES)
        region = region_id or self.credentials.get("region_id") or ""
        self._ecs("DeleteImage", {"RegionId": region, "ImageId": image_id}, region=region)

    def import_image(self, *, image_name: str, oss_bucket: str, oss_object: str,
                     image_format: str = "QCOW2", platform: str = "Others Linux",
                     architecture: str = "x86_64", os_type: str = "linux",
                     disk_image_size: int | None = None, role_name: str | None = None,
                     region_id: str | None = None) -> dict:
        """ImportImage：把同地域 OSS 里的镜像文件导入为自定义镜像。

        返回 {image_id, task_id, region_id}（官方返回 ImageId/TaskId/RegionId）。
        阿里云错误原样透出（错误码+文案）；角色未授权时追加控制台授权引导。
        """
        self.require(Capability.IMAGES)
        region = region_id or self.credentials.get("region_id") or ""
        params = build_import_image_params(
            region_id=region, image_name=image_name, oss_bucket=oss_bucket,
            oss_object=oss_object, image_format=image_format, platform=platform,
            architecture=architecture, os_type=os_type,
            disk_image_size=disk_image_size, role_name=role_name)
        try:
            resp = self._ecs("ImportImage", params, region=region)
        except ProviderError as exc:
            if any(h in exc.message for h in _IMAGE_IMPORT_ROLE_HINTS):
                raise ProviderError(
                    exc.code,
                    f"{exc.message}；首次导入需先在阿里云 RAM 控制台给 ECS 授权："
                    f"创建角色 {IMAGE_IMPORT_DEFAULT_ROLE}（信任 ecs.aliyuncs.com）"
                    f"并附加系统策略 AliyunECSImageImportRolePolicy，授权后再重试",
                    exc.http_status)
            raise
        return {
            "image_id": resp.get("ImageId", ""),
            "task_id": resp.get("TaskId", ""),
            "region_id": resp.get("RegionId", region),
        }

    # ---------------- 费用（BSS） ----------------
    # 国内站 business.aliyuncs.com；国际站账号调国内站报 AuthSiteFail，需切
    # business.ap-southeast-1.aliyuncs.com（官方文档 BSS OpenAPI 国际站 endpoint）。
    _BSS_DOMAINS = ("business.aliyuncs.com", "business.ap-southeast-1.aliyuncs.com")

    def _bss(self, action: str, params: dict | None = None) -> dict:
        """BSS 通用调用：国内站优先，AuthSiteFail 时自动切换国际站 endpoint 重试。"""
        from aliyunsdkcore.request import CommonRequest
        import json as _json
        region = self.credentials.get("region_id") or ""
        client, _ = self._client(region)
        last_exc: Exception | None = None
        for domain in self._BSS_DOMAINS:
            req = CommonRequest()
            req.set_domain(domain)
            req.set_version("2017-12-14")
            req.set_action_name(action)
            req.set_method("POST")
            req.set_protocol_type("https")
            req.set_accept_format("json")
            for k, v in (params or {}).items():
                if v is not None:
                    req.add_query_param(k, str(v))
            try:
                raw = client.do_action_with_exception(req)
                return _json.loads(raw.decode("utf-8", errors="replace"))
            except Exception as exc:
                if "AuthSiteFail" not in str(exc):
                    raise ProviderError(3104, f"阿里云 BSS 调用失败 [{action}]：{str(exc)[:200]}", 502)
                last_exc = exc
                log.info("BSS %s 在 %s 返回 AuthSiteFail，切换国际站 endpoint 重试", action, domain)
        raise ProviderError(3104, f"阿里云 BSS 调用失败 [{action}]：{str(last_exc)[:200]}", 502)

    def get_account_balance(self) -> dict:
        """账户余额（BSS QueryAccountBalance）。"""
        data = self._bss("QueryAccountBalance")
        d = data.get("Data", {})
        return {
            "available_amount": d.get("AvailableAmount", ""),
            "credit_amount": d.get("CreditAmount", ""),
            "currency": d.get("Currency", "CNY"),
            "mybank_credit_amount": d.get("MybankCreditAmount", ""),
        }

    def get_month_bill(self) -> dict:
        """当月账单汇总（BSS DescribeInstanceBill 按产品分组）。"""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        cycle = now.strftime("%Y-%m")
        data = self._bss("DescribeInstanceBill", {
            "BillingCycle": cycle,
            "PageNum": 1,
            "PageSize": 200,
            "IsGroupByProduct": "true",
        })
        d = data.get("Data", {})
        raw_items = d.get("Items", [])
        # Items 可能是 list 或 {"Item": [...]}
        items = raw_items if isinstance(raw_items, list) else raw_items.get("Item", [])
        products = []
        total = 0.0
        for it in items:
            amt = float(it.get("PretaxAmount", 0) or 0)
            total += amt
            products.append({
                "product": it.get("ProductName", ""),
                "product_code": it.get("ProductCode", ""),
                "amount": round(amt, 2),
                "currency": it.get("Currency", "CNY"),
            })
        products.sort(key=lambda x: -x["amount"])
        return {"billing_cycle": d.get("BillingCycle", cycle), "total": round(total, 2), "products": products}

    # ---------------- CDT 流量 ----------------
    def _cdt_traffic_details(self) -> tuple[list[dict], bool]:
        """拉全账号的 TrafficDetails，返回 (明细, 是否取全)。

        防御两点，都是“少算流量”的坑（少算意味着保护失效）：
        1. 明细多在顶层 TrafficDetails，少数包在 Data 里，两种都认；
        2. 分页：返回 NextToken 时按 token 续拉（上限 5 页），没取全时 complete=False，
           调用方据此拒绝把“没有这个地域”解释成“用量为 0”。
        """
        from aliyunsdkcore.request import CommonRequest

        client, _ = self._client(CDT_REGION)
        details: list[dict] = []
        token = ""
        for _ in range(_CDT_MAX_PAGES):
            req = CommonRequest()
            req.set_domain(CDT_DOMAIN)
            req.set_version(CDT_VERSION)
            req.set_action_name("ListCdtInternetTraffic")
            req.set_method("POST")
            req.set_protocol_type("https")
            req.set_accept_format("json")
            if token:
                req.add_query_param("NextToken", token)
            try:
                raw = client.do_action_with_exception(req)
            except Exception as exc:
                raise ProviderError(3104, f"阿里云 CDT 流量查询失败：{str(exc)[:200]}", 502)
            try:
                data = json.loads(_text(raw))
            except ValueError as exc:
                raise ProviderError(3104, f"阿里云 CDT 返回解析失败：{exc}", 502)
            nested = data.get("Data")
            payload = nested if isinstance(nested, dict) else data
            items = payload.get("TrafficDetails") or []
            if isinstance(items, dict):
                items = [items]
            details.extend(items)
            token = str(data.get("NextToken") or payload.get("NextToken") or "").strip()
            if not token:
                return details, True
        return details, False

    def get_cdt_traffic_all(self) -> list[dict]:
        """CDT 当月累计流量（GB）：两个流量包各一条。

        一次接口调用返回全部地域明细，这里按池分别求和（中国内地 20GB /
        非中国内地 200GB），每条 {pool, pool_label, used_gb, quota_gb,
        available, error, error_kind}。读不到某池明细时该条 used_gb 为 None
        且 available=False，绝不折算成 0——0 的含义是“本月没跑流量”，
        会把后续的流量保护悄悄关掉。
        """
        self.require(Capability.CDT)
        pools = (CDT_POOL_CHINA, CDT_POOL_INTERNATIONAL)

        def _base(pool: str) -> dict:
            return {"pool": pool, "pool_label": CDT_POOL_LABELS[pool],
                    "quota_gb": CDT_POOL_QUOTAS[pool]}

        try:
            details, complete = self._cdt_traffic_details()
        except ProviderError as exc:
            return [{**_base(p), "used_gb": None, "available": False,
                     "error": exc.message, "error_kind": _classify_cdt_error(exc.message)}
                    for p in pools]
        if not details:
            return [{**_base(p), "used_gb": None, "available": False,
                     "error": "CDT 接口调用成功，但本月暂无流量记录", "error_kind": "api"}
                    for p in pools]
        out = []
        for pool in pools:
            matched = []
            for item in details:
                # 字段名两个版本都认：文档写 BusinessRegionId，少数返回里是 RegionId
                item_region = str(item.get("BusinessRegionId") or item.get("RegionId") or "").strip()
                if not item_region:
                    continue
                if cdt_pool_of(item_region) == pool:
                    matched.append(item)
            if not matched and not complete:
                # 没匹配到同池明细且分页没取全：可能就在没拉到的那几页里，不能当成 0
                out.append({**_base(pool), "used_gb": None, "available": False,
                            "error": "CDT 流量分页未取全，无法判定用量", "error_kind": "api"})
                continue
            total_bytes = sum(float(item.get("Traffic", 0) or 0) for item in matched)
            out.append({**_base(pool), "used_gb": round(total_bytes / (1024 ** 3), 4),
                        "available": True, "error": None, "error_kind": None})
        return out

    def get_cdt_traffic(self) -> dict:
        """单池兼容入口：返回租户地域所属流量包的那一条（实时判定仍按存的地域走）。"""
        region = self.credentials.get("region_id") or ""
        pool = cdt_pool_of(region)
        for entry in self.get_cdt_traffic_all():
            if entry["pool"] == pool:
                return entry
        return {"pool": pool, "pool_label": CDT_POOL_LABELS[pool],
                "quota_gb": CDT_POOL_QUOTAS[pool], "used_gb": None,
                "available": False, "error": "未取到该流量包数据", "error_kind": "api"}

    # ---------------- 抢占式实例任务支持 ----------------
    def list_instance_types(self, zone_id: str = "", region_id: str | None = None) -> list[dict]:
        """可用实例规格（用于抢占式任务选择）。"""
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {"RegionId": region}
        if zone_id:
            params["ZoneId"] = zone_id
        resp = self._ecs("DescribeInstanceTypes", params, region=region)
        out = []
        for t in resp.get("InstanceTypes", {}).get("InstanceType", []):
            out.append({
                "id": t.get("InstanceTypeId", ""),
                "cpu": t.get("CpuCoreCount"),
                "memory_gb": t.get("MemorySize"),
                "family": t.get("InstanceTypeFamily", ""),
            })
        return out

    def list_vswitches(self, zone_id: str = "", region_id: str | None = None) -> list[dict]:
        """交换机列表（创建实例需要 VSwitchId）。"""
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {"RegionId": region, "PageSize": 50}
        if zone_id:
            params["ZoneId"] = zone_id
        resp = self._ecs("DescribeVSwitches", params, region=region)
        out = []
        for v in resp.get("VSwitches", {}).get("VSwitch", []):
            out.append({
                "id": v.get("VSwitchId", ""),
                "name": v.get("VSwitchName") or v.get("VSwitchId", ""),
                "zone_id": v.get("ZoneId", ""),
                "cidr": v.get("CidrBlock", ""),
                "vpc_id": v.get("VpcId", ""),
            })
        return out

    def create_instance(self, spec: dict) -> dict:
        """创建按量付费实例（与抢占式同 RunInstances，去掉 SpotStrategy）。"""
        self.require(Capability.INSTANCES)
        region = spec.get("region_id") or self.credentials.get("region_id") or ""
        params: dict = {
            "RegionId": spec["region_id"],
            "ZoneId": spec.get("zone_id", ""),
            "ImageId": spec["image_id"],
            "InstanceType": spec["instance_type"],
            "VSwitchId": spec["vswitch_id"],
            "SecurityGroupId": spec["security_group_id"],
            "InstanceChargeType": "PostPaid",
            "InstanceName": spec.get("instance_name", "panel-instance"),
            "SystemDisk.Category": spec.get("system_disk_category", "cloud_essd"),
            "SystemDisk.Size": spec.get("system_disk_size", 40),
            "InternetMaxBandwidthOut": spec.get("bandwidth_out", 5),
            "InternetChargeType": spec.get("internet_charge_type", "PayByTraffic"),
            "Password": spec.get("password", ""),
            "MinAmount": 1,
            "MaxAmount": 1,
        }
        params = {k: v for k, v in params.items() if v != "" and v is not None}
        resp = self._ecs("RunInstances", params, region=region)
        ids = resp.get("InstanceIdSets", {}).get("InstanceIdSet", [])
        return {"instance_ids": ids}

    def run_spot_instance(self, spec: dict) -> dict:
        """创建抢占式实例（单次尝试）。spec 字段见抢占式任务模型。"""
        self.require(Capability.SPOT)
        region = self.credentials.get("region_id") or ""
        params: dict = {
            "RegionId": spec["region_id"],
            "ZoneId": spec.get("zone_id", ""),
            "ImageId": spec["image_id"],
            "InstanceType": spec["instance_type"],
            "VSwitchId": spec["vswitch_id"],
            "SecurityGroupId": spec["security_group_id"],
            "InstanceChargeType": "PostPaid",
            "SpotStrategy": spec.get("spot_strategy", "SpotWithPriceLimit"),
            "InstanceName": spec.get("instance_name", "panel-spot"),
            "SystemDisk.Category": spec.get("system_disk_category", "cloud_essd"),
            "SystemDisk.Size": spec.get("system_disk_size", 40),
            "InternetMaxBandwidthOut": spec.get("bandwidth_out", 5),
            "PasswordInherit": "true",
            "MinAmount": 1,
            "MaxAmount": 1,
        }
        if spec.get("spot_strategy", "SpotWithPriceLimit") == "SpotWithPriceLimit":
            params["SpotPriceLimit"] = spec.get("spot_price_limit", "")
        # 清理空值
        params = {k: v for k, v in params.items() if v != "" and v is not None}
        resp = self._ecs("RunInstances", params, region=region)
        ids = resp.get("InstanceIdSets", {}).get("InstanceIdSet", [])
        return {"instance_ids": ids}

    # ---------------- 安全组 ----------------
    def list_security_groups(self, region_id: str | None = None) -> list[CloudSecurityGroup]:
        self.require(Capability.SECURITY_GROUPS)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._ecs("DescribeSecurityGroups", {"RegionId": region}, region=region)
        out = []
        for sg in resp.get("SecurityGroups", {}).get("SecurityGroup", []):
            out.append(CloudSecurityGroup(
                id=sg.get("SecurityGroupId", ""),
                name=sg.get("SecurityGroupName") or sg.get("SecurityGroupId", ""),
                provider="aliyun",
                region=region,
                description=sg.get("Description") or "",
                raw=sg,
            ))
        return out

    # ---------------- 安全组规则（对标安全组页） ----------------
    def list_security_group_rules(self, sg_id: str, region_id: str | None = None) -> list[dict]:
        self.require(Capability.SECURITY_GROUPS)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._ecs("DescribeSecurityGroupAttribute", {
            "RegionId": region, "SecurityGroupId": sg_id,
        }, region=region)
        out = []
        for perm in resp.get("Permissions", {}).get("Permission", []):
            direction = (perm.get("Direction") or "").lower()
            out.append({
                "direction": direction,  # ingress / egress
                "protocol": perm.get("IpProtocol", ""),
                "port_range": perm.get("PortRange", ""),
                "cidr": perm.get("SourceCidrIp") or perm.get("DestCidrIp") or "",
                "policy": perm.get("Policy", ""),
                "priority": perm.get("Priority", ""),
                "description": perm.get("Description", ""),
            })
        return out

    def authorize_security_group_rule(
        self, sg_id: str, direction: str, protocol: str, port_range: str,
        cidr: str, description: str = "", region_id: str | None = None,
    ) -> None:
        self.require(Capability.SECURITY_GROUPS)
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {
            "RegionId": region, "SecurityGroupId": sg_id,
            "IpProtocol": protocol, "PortRange": port_range,
            "Policy": "accept", "Priority": 1,
            "Description": description or "",
        }
        if direction == "egress":
            params["DestCidrIp"] = cidr
        else:
            params["SourceCidrIp"] = cidr
        self._ecs("AuthorizeSecurityGroup", params, region=region)

    def revoke_security_group_rule(
        self, sg_id: str, direction: str, protocol: str, port_range: str,
        cidr: str, region_id: str | None = None,
    ) -> None:
        self.require(Capability.SECURITY_GROUPS)
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {
            "RegionId": region, "SecurityGroupId": sg_id,
            "IpProtocol": protocol, "PortRange": port_range,
            "Policy": "accept", "Priority": 1,
        }
        if direction == "egress":
            params["DestCidrIp"] = cidr
        else:
            params["SourceCidrIp"] = cidr
        self._ecs("RevokeSecurityGroup", params, region=region)

    def create_security_group(
        self, name: str, description: str = "", vpc_id: str = "",
        region_id: str | None = None,
    ) -> dict:
        self.require(Capability.SECURITY_GROUPS)
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {
            "RegionId": region, "SecurityGroupName": name,
            "Description": description or name,
        }
        if vpc_id:
            params["VpcId"] = vpc_id
        resp = self._ecs("CreateSecurityGroup", params, region=region)
        return {"security_group_id": resp.get("SecurityGroupId", "")}

    def delete_security_group(self, sg_id: str, region_id: str | None = None) -> None:
        self.require(Capability.SECURITY_GROUPS)
        region = region_id or self.credentials.get("region_id") or ""
        self._ecs("DeleteSecurityGroup", {"RegionId": region, "SecurityGroupId": sg_id}, region=region)

    # ---------------- 磁盘（对标卷管理） ----------------
    def list_volumes(self, region_id: str | None = None) -> list[CloudVolume]:
        from ..base import CloudVolume
        self.require(Capability.VOLUMES)
        region = region_id or self.credentials.get("region_id") or ""
        items: list[dict] = []
        page, size = 1, 50
        while True:
            resp = self._ecs("DescribeDisks", {
                "RegionId": region, "PageNumber": page, "PageSize": size,
            }, region=region)
            batch = resp.get("Disks", {}).get("Disk", [])
            items.extend(batch)
            total = int(resp.get("TotalCount", 0))
            if page * size >= total or not batch:
                break
            page += 1
        out = []
        for d in items:
            out.append(CloudVolume(
                id=d.get("DiskId", ""),
                name=d.get("DiskName") or d.get("DiskId", ""),
                provider="aliyun",
                region=region,
                zone=d.get("ZoneId", ""),
                size_gb=d.get("Size"),
                status=d.get("Status", ""),
                volume_type=d.get("Category", ""),
                attached_instance_id=d.get("InstanceId") or None,
                attached_instance_name=None,
                created_at=d.get("CreationTime"),
                raw=d,
            ))
        return out

    def resize_disk(self, disk_id: str, new_size_gb: int) -> None:
        self.require(Capability.VOLUMES)
        region = self.credentials.get("region_id") or ""
        self._ecs("ResizeDisk", {
            "RegionId": region, "DiskId": disk_id, "NewSize": new_size_gb,
        }, region=region)

    # ---------------- 快照（对标定制映像） ----------------
    def list_snapshots(self, disk_id: str | None = None) -> list[dict]:
        self.require(Capability.SNAPSHOTS)
        region = self.credentials.get("region_id") or ""
        params: dict = {"RegionId": region, "PageSize": 50}
        if disk_id:
            params["DiskId"] = disk_id
        resp = self._ecs("DescribeSnapshots", params, region=region)
        out = []
        for s in resp.get("Snapshots", {}).get("Snapshot", []):
            out.append({
                "id": s.get("SnapshotId", ""),
                "name": s.get("SnapshotName") or s.get("SnapshotId", ""),
                "disk_id": s.get("SourceDiskId", ""),
                "disk_name": s.get("SourceDiskName", ""),
                "size_gb": s.get("SourceDiskSize"),
                "status": s.get("Status", ""),
                "progress": s.get("Progress", ""),
                "created_at": s.get("CreationTime", ""),
                "usage": s.get("Usage", ""),
            })
        return out

    def create_snapshot(self, disk_id: str, name: str = "") -> dict:
        self.require(Capability.SNAPSHOTS)
        region = self.credentials.get("region_id") or ""
        resp = self._ecs("CreateSnapshot", {
            "RegionId": region, "DiskId": disk_id,
            "SnapshotName": name or f"panel-{disk_id[-8:]}",
        }, region=region)
        return {"snapshot_id": resp.get("SnapshotId", "")}

    def delete_snapshot(self, snapshot_id: str) -> None:
        self.require(Capability.SNAPSHOTS)
        region = self.credentials.get("region_id") or ""
        self._ecs("DeleteSnapshot", {"RegionId": region, "SnapshotId": snapshot_id}, region=region)

    # ---------------- EIP（对标换公网 IP） ----------------
    def list_eips(self) -> list[dict]:
        self.require(Capability.EIP)
        region = self.credentials.get("region_id") or ""
        resp = self._ecs("DescribeEipAddresses", {"RegionId": region}, region=region)
        out = []
        for e in resp.get("EipAddresses", {}).get("EipAddress", []):
            out.append({
                "id": e.get("AllocationId", ""),
                "ip": e.get("IpAddress", ""),
                "status": e.get("Status", ""),
                "instance_id": e.get("InstanceId", ""),
                "instance_type": e.get("InstanceType", ""),
                "bandwidth": e.get("Bandwidth", ""),
                "internet_charge_type": e.get("InternetChargeType", ""),
                "created_at": e.get("CreationTime", ""),
            })
        return out

    def allocate_eip(self, bandwidth: int = 5) -> dict:
        self.require(Capability.EIP)
        region = self.credentials.get("region_id") or ""
        resp = self._ecs("AllocateEipAddress", {
            "RegionId": region, "Bandwidth": bandwidth,
            "InternetChargeType": "PayByTraffic",
        }, region=region)
        return {"allocation_id": resp.get("AllocationId", ""), "ip": resp.get("EipAddress", "")}

    def associate_eip(self, allocation_id: str, instance_id: str) -> None:
        self.require(Capability.EIP)
        region = self.credentials.get("region_id") or ""
        self._ecs("AssociateEipAddress", {
            "RegionId": region, "AllocationId": allocation_id, "InstanceId": instance_id,
        }, region=region)

    def unassociate_eip(self, allocation_id: str, instance_id: str) -> None:
        self.require(Capability.EIP)
        region = self.credentials.get("region_id") or ""
        self._ecs("UnassociateEipAddress", {
            "RegionId": region, "AllocationId": allocation_id, "InstanceId": instance_id,
        }, region=region)

    def release_eip(self, allocation_id: str) -> None:
        self.require(Capability.EIP)
        region = self.credentials.get("region_id") or ""
        self._ecs("ReleaseEipAddress", {"RegionId": region, "AllocationId": allocation_id}, region=region)

    # ---------------- 监控（CMS，对标监视 Tab） ----------------
    def get_instance_metrics(self, instance_id: str, hours: int = 6, region_id: str | None = None) -> list[dict]:
        """CMS DescribeMetricList：CPU/内存/内外网带宽。"""
        from datetime import datetime, timedelta, timezone
        self.require(Capability.MONITORING)
        region = region_id or self.credentials.get("region_id") or ""
        client, _ = self._client(region)
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=max(1, min(hours, 72)))
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        # 注意：返回给前端的 metric 字段保持旧 code（internet_in 等，前端按
        # code 查图），实际向 CMS 查的名字必须是 acs_ecs_dashboard 里真实
        # 存在的 PascalCase 名；旧的小写名（internet_in/intranet_in/cpu_total）
        # CMS 直接 400 "metric is not exist"，四张网卡图全灭、CPU 也没数据。
        # 已用 DescribeMetricMetaList + 真实例逐项验过：Rate 系列 6 点全有。
        metrics = [
            ("cpu_total", "CPUUtilization", "CPU 使用率", "%"),
            ("memory_usedutilization", "memory_usedutilization", "内存使用率", "%"),
            ("intranet_in", "IntranetInRate", "内网入带宽", "bit/s"),
            ("intranet_out", "IntranetOutRate", "内网出带宽", "bit/s"),
            ("internet_in", "InternetInRate", "公网入带宽", "bit/s"),
            ("internet_out", "InternetOutRate", "公网出带宽", "bit/s"),
        ]
        charts = []
        for code, cms_metric, title, _unit in metrics:
            try:
                points = [{"time": t, "value": v}
                          for t, v in self._cms_metric(client, region, instance_id, cms_metric, start, end, fmt)]
                charts.append({"metric": code, "title": title, "points": points})
            except Exception as exc:
                log.warning("阿里云指标 %s 查询失败: %s", code, exc)
                charts.append({"metric": code, "title": title, "points": [],
                               "error": str(exc)[:150]})
        return charts

    def _cms_metric(self, client, region: str, instance_id: str, metric: str,
                   start, end, fmt: str) -> list[tuple]:
        from aliyunsdkcore.request import CommonRequest
        req = CommonRequest()
        req.set_domain(f"metrics.{region}.aliyuncs.com")
        req.set_version("2019-01-01")
        req.set_action_name("DescribeMetricList")
        req.set_method("POST")
        req.set_protocol_type("https")
        req.set_accept_format("json")
        req.add_query_param("Namespace", "acs_ecs_dashboard")
        req.add_query_param("MetricName", metric)
        req.add_query_param("Dimensions", f'[{{"instanceId": "{instance_id}"}}]')
        req.add_query_param("StartTime", start.strftime(fmt))
        req.add_query_param("EndTime", end.strftime(fmt))
        req.add_query_param("Period", "3600")
        import json as _json
        raw = client.do_action_with_exception(req)
        data = _json.loads(raw.decode("utf-8", errors="replace"))
        datapoints = _json.loads(data.get("Datapoints", "[]"))
        out = []
        for dp in datapoints:
            # CMS 返回 {"timestamp": 169..., "Minimum": x, "Average": y, "Maximum": z}
            ts = dp.get("timestamp")
            val = dp.get("Average", dp.get("Maximum", dp.get("Minimum")))
            if ts is not None and val is not None:
                from datetime import datetime as _dt, timezone as _tz
                t = _dt.fromtimestamp(ts / 1000, tz=_tz.utc).strftime("%Y-%m-%d %H:%M")
                out.append((t, round(float(val), 2)))
        out.sort(key=lambda x: x[0])
        return out

    # ---------------- RAM 子用户 ----------------
    def _ram(self, action: str, params: dict | None = None) -> dict:
        """RAM 是全局服务，endpoint 为 ram.aliyuncs.com（无地域）。"""
        client, _ = self._client(self.credentials.get("region_id") or "cn-hangzhou")
        from aliyunsdkcore.request import CommonRequest

        req = CommonRequest()
        req.set_domain("ram.aliyuncs.com")
        req.set_version("2015-05-01")
        req.set_action_name(action)
        req.set_method("POST")
        req.set_protocol_type("https")
        req.set_accept_format("json")
        for k, v in (params or {}).items():
            if v is not None and v != "":
                req.add_query_param(k, str(v))
        try:
            raw = client.do_action_with_exception(req)
        except Exception as exc:
            raise ProviderError(3104, f"阿里云 RAM 调用失败 [{action}]：{str(exc)[:200]}", 502)
        try:
            import json as _json

            return _json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise ProviderError(3104, f"阿里云 RAM 返回解析失败 [{action}]：{exc}", 502)

    def list_ram_users(self) -> list[dict]:
        self.require(Capability.RAM)
        users: list[dict] = []
        marker: str | None = None
        while True:
            p: dict = {"MaxItems": 100}
            if marker:
                p["Marker"] = marker
            resp = self._ram("ListUsers", p)
            for u in resp.get("Users", {}).get("User", []):
                users.append({
                    "user_name": u.get("UserName", ""),
                    "display_name": u.get("DisplayName", ""),
                    "mobile": u.get("MobilePhone", ""),
                    "email": u.get("Email", ""),
                    "comments": u.get("Comments", ""),
                    "create_date": u.get("CreateDate", ""),
                })
            if resp.get("IsTruncated"):
                marker = resp.get("Marker")
                if not marker:
                    break
            else:
                break
        return users

    def create_ram_user(self, user_name: str, display_name: str = "",
                        mobile_phone: str = "", email: str = "", comments: str = "") -> dict:
        self.require(Capability.RAM)
        if not user_name or not user_name.strip():
            raise ProviderError(3400, "用户名不能为空", 400)
        resp = self._ram("CreateUser", {
            "UserName": user_name.strip(),
            "DisplayName": display_name.strip(),
            "MobilePhone": mobile_phone.strip(),
            "Email": email.strip(),
            "Comments": comments.strip(),
        })
        u = resp.get("User", {})
        return {"user_name": u.get("UserName", user_name.strip())}

    def delete_ram_user(self, user_name: str) -> None:
        self.require(Capability.RAM)
        # 先删掉该用户的所有 AccessKey，否则删除用户会失败
        for k in self.list_access_keys(user_name):
            self.delete_access_key(user_name, k["access_key_id"])
        self._ram("DeleteUser", {"UserName": user_name})

    def list_access_keys(self, user_name: str) -> list[dict]:
        self.require(Capability.RAM)
        resp = self._ram("ListAccessKeys", {"UserName": user_name})
        return [{
            "access_key_id": k.get("AccessKeyId", ""),
            "status": k.get("Status", ""),
            "create_date": k.get("CreateDate", ""),
        } for k in resp.get("AccessKeys", {}).get("AccessKey", [])]

    def create_access_key(self, user_name: str) -> dict:
        self.require(Capability.RAM)
        resp = self._ram("CreateAccessKey", {"UserName": user_name})
        k = resp.get("AccessKey", {})
        return {
            "access_key_id": k.get("AccessKeyId", ""),
            "access_key_secret": k.get("AccessKeySecret", ""),  # 仅此一次返回明文
        }

    def delete_access_key(self, user_name: str, access_key_id: str) -> None:
        self.require(Capability.RAM)
        self._ram("DeleteAccessKey", {"UserName": user_name, "UserAccessKeyId": access_key_id})


    # ---------------- VPC / 交换机 ----------------
    def list_vpcs(self, region_id: str | None = None) -> list[dict]:
        self.require(Capability.VPC)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._ecs("DescribeVpcs", {"RegionId": region}, region=region)
        out = []
        for v in resp.get("Vpcs", {}).get("Vpc", []):
            out.append({
                "id": v.get("VpcId", ""),
                "name": v.get("VpcName") or v.get("VpcId", ""),
                "cidr": v.get("CidrBlock", ""),
                "description": v.get("Description") or "",
                "status": v.get("Status", ""),
            })
        return out

    def create_vpc(
        self, name: str, cidr: str, description: str = "",
        region_id: str | None = None,
    ) -> dict:
        self.require(Capability.VPC)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._ecs("CreateVpc", {
            "RegionId": region, "VpcName": name,
            "CidrBlock": cidr, "Description": description or name,
        }, region=region)
        return {"vpc_id": resp.get("VpcId", "")}

    def delete_vpc(self, vpc_id: str, region_id: str | None = None) -> None:
        self.require(Capability.VPC)
        region = region_id or self.credentials.get("region_id") or ""
        self._ecs("DeleteVpc", {"RegionId": region, "VpcId": vpc_id}, region=region)

    def list_vswitches_full(
        self, vpc_id: str = "", region_id: str | None = None,
    ) -> list[dict]:
        """交换机完整列表（支持按 VPC 过滤）；与抢占式表单用的 list_vswitches(zone_id) 区分。"""
        self.require(Capability.VPC)
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {"RegionId": region}
        if vpc_id:
            params["VpcId"] = vpc_id
        resp = self._ecs("DescribeVSwitches", params, region=region)
        out = []
        for sw in resp.get("VSwitches", {}).get("VSwitch", []):
            out.append({
                "id": sw.get("VSwitchId", ""),
                "name": sw.get("VSwitchName") or sw.get("VSwitchId", ""),
                "cidr": sw.get("CidrBlock", ""),
                "zone_id": sw.get("ZoneId", ""),
                "vpc_id": sw.get("VpcId", ""),
                "status": sw.get("Status", ""),
            })
        return out

    def create_vswitch(
        self, vpc_id: str, zone_id: str, cidr: str, name: str = "",
        description: str = "", region_id: str | None = None,
    ) -> dict:
        self.require(Capability.VPC)
        region = region_id or self.credentials.get("region_id") or ""
        params: dict = {
            "RegionId": region, "VpcId": vpc_id, "ZoneId": zone_id,
            "CidrBlock": cidr, "Description": description or name,
        }
        if name:
            params["VSwitchName"] = name
        resp = self._ecs("CreateVSwitch", params, region=region)
        return {"vswitch_id": resp.get("VSwitchId", "")}

    def delete_vswitch(self, vswitch_id: str, region_id: str | None = None) -> None:
        self.require(Capability.VPC)
        region = region_id or self.credentials.get("region_id") or ""
        self._ecs("DeleteVSwitch", {"RegionId": region, "VSwitchId": vswitch_id}, region=region)

    # ---------------- OSS 对象存储 ----------------
    def _oss_auth(self, region_id: str | None = None):
        """返回 (oss2.Auth, endpoint)。OSS endpoint 格式为 oss-{region}.aliyuncs.com。"""
        import oss2
        ak = self.credentials.get("access_key_id", "")
        sk = self.credentials.get("access_key_secret", "")
        if not ak or not sk:
            raise ProviderError(3101, "阿里云 AK/SK 未配置", 502)
        region = region_id or self.credentials.get("region_id") or "cn-hangzhou"
        return oss2.Auth(ak, sk), f"https://oss-{region}.aliyuncs.com"

    def _oss_bucket(self, bucket_name: str, region_id: str | None = None):
        """内部 helper：返回 oss2.Bucket 对象。"""
        import oss2
        auth, endpoint = self._oss_auth(region_id)
        return oss2.Bucket(auth, endpoint, bucket_name)

    def list_buckets(self, region_id: str | None = None) -> list[dict]:
        """列出所有 Bucket（OSS Bucket 是全局的，不分 region，但 endpoint 仍需一个 region）。"""
        self.require(Capability.OSS)
        import oss2
        try:
            auth, endpoint = self._oss_auth(region_id)
            result = oss2.Service(auth, endpoint).list_buckets()
            out = []
            for b in result.buckets:
                out.append({
                    "name": b.name,
                    "location": b.location or "",
                    "creation_date": b.creation_date.isoformat() if b.creation_date else "",
                    "storage_class": b.storage_class or "",
                })
            return out
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    def list_objects(self, bucket_name: str, prefix: str = "", max_keys: int = 100,
                     region_id: str | None = None) -> list[dict]:
        self.require(Capability.OSS)
        try:
            bucket = self._oss_bucket(bucket_name, region_id)
            result = bucket.list_objects(prefix=prefix, max_keys=max(1, min(max_keys, 1000)))
            out = []
            for o in result.object_list:
                out.append({
                    "key": o.key,
                    "size": o.size,
                    "last_modified": o.last_modified.isoformat() if o.last_modified else "",
                    "etag": (o.etag or "").strip('"'),
                    # 目录按 key 后缀 "/" 判断
                    "type": "dir" if o.key.endswith("/") else (o.type or ""),
                })
            return out
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    def create_bucket(self, bucket_name: str, region_id: str | None = None) -> dict:
        self.require(Capability.OSS)
        try:
            bucket = self._oss_bucket(bucket_name, region_id)
            bucket.create_bucket()  # 默认私有权限；在 endpoint 所在 region 建桶
            return {"bucket_name": bucket_name}
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    def delete_bucket(self, bucket_name: str, region_id: str | None = None) -> None:
        """删除 Bucket（仅空桶能删，异常透传为 ProviderError）。"""
        self.require(Capability.OSS)
        try:
            self._oss_bucket(bucket_name, region_id).delete_bucket()
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    def delete_object(self, bucket_name: str, key: str, region_id: str | None = None) -> None:
        self.require(Capability.OSS)
        try:
            self._oss_bucket(bucket_name, region_id).delete_object(key)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    def get_object_url(self, bucket_name: str, key: str, expires: int = 3600,
                       region_id: str | None = None) -> str:
        """生成带签名的临时 URL，用于前端下载/预览。"""
        self.require(Capability.OSS)
        try:
            bucket = self._oss_bucket(bucket_name, region_id)
            return bucket.sign_url("GET", key, max(60, min(expires, 7 * 24 * 3600)))
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    def put_object(self, bucket_name: str, key: str, data: bytes,
                   region_id: str | None = None) -> dict:
        """上传文件内容（data 为 bytes）。"""
        self.require(Capability.OSS)
        try:
            bucket = self._oss_bucket(bucket_name, region_id)
            result = bucket.put_object(key, data)
            return {
                "key": key,
                "etag": (result.etag or "").strip('"'),
                "request_id": result.request_id,
            }
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 调用失败：{str(exc)[:200]}", 502)

    # ---- OSS 分片上传（大文件：不整文件读内存、失败 abort 不留残留分片）----
    def initiate_multipart_upload(self, bucket_name: str, key: str,
                                  region_id: str | None = None) -> str:
        """初始化分片上传，返回 OSS upload_id。"""
        self.require(Capability.OSS)
        try:
            result = self._oss_bucket(bucket_name, region_id).init_multipart_upload(key)
            return result.upload_id
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 分片上传初始化失败：{str(exc)[:300]}", 502)

    def upload_part(self, bucket_name: str, key: str, upload_id: str, part_number: int,
                    data: bytes, region_id: str | None = None) -> str:
        """上传单个分片（data 仅一片大小），返回 etag。"""
        self.require(Capability.OSS)
        try:
            result = self._oss_bucket(bucket_name, region_id).upload_part(
                key, upload_id, part_number, data)
            return (result.etag or "").strip('"')
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 分片 {part_number} 上传失败：{str(exc)[:300]}", 502)

    def complete_multipart_upload(self, bucket_name: str, key: str, upload_id: str,
                                  parts: list[tuple[int, str]],
                                  region_id: str | None = None) -> dict:
        """合并分片。parts 为 [(part_number, etag), ...]，按编号排序后提交。"""
        self.require(Capability.OSS)
        try:
            from oss2.models import PartInfo
            part_infos = [PartInfo(n, etag) for n, etag in sorted(parts)]
            result = self._oss_bucket(bucket_name, region_id).complete_multipart_upload(
                key, upload_id, part_infos)
            return {
                "key": key,
                "etag": (result.etag or "").strip('"'),
                "request_id": result.request_id,
            }
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 分片合并失败：{str(exc)[:300]}", 502)

    def abort_multipart_upload(self, bucket_name: str, key: str, upload_id: str,
                               region_id: str | None = None) -> None:
        """取消分片上传并清理已传分片（失败不留残留）。"""
        self.require(Capability.OSS)
        try:
            self._oss_bucket(bucket_name, region_id).abort_multipart_upload(key, upload_id)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(3104, f"OSS 分片取消失败：{str(exc)[:300]}", 502)

    def _rds(self, action: str, params: dict | None = None, region: str | None = None) -> dict:
        """RDS API（product=Rds, version=2014-08-15）通用封装。"""
        client = self._client(region or self.credentials.get("region_id"))
        p = dict(params or {})
        if region:
            p["_region"] = region
        return self._do(client, action, p, version="2014-08-15", product="Rds")

    # ---------------- RDS 数据库 ----------------
    def list_db_instances(self, region_id: str | None = None) -> list[dict]:
        self.require(Capability.RDS)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._rds("DescribeDBInstances", {"RegionId": region}, region=region)
        out = []
        for it in resp.get("Items", {}).get("DBInstance", []):
            out.append({
                "id": it.get("DBInstanceId", ""),
                "name": it.get("DBInstanceDescription") or it.get("DBInstanceId", ""),
                "engine": it.get("Engine", ""),
                "engine_version": it.get("EngineVersion", ""),
                "status": it.get("DBInstanceStatus", ""),
                "instance_class": it.get("DBInstanceClass", ""),
                "memory": it.get("InstanceMemory"),  # 单位 MB
                "storage": it.get("DBInstanceStorage"),  # 单位 GB
                "connection": it.get("ConnectionString", ""),
                "port": it.get("Port", ""),
                "region": it.get("RegionId", "") or region,
                "creation_time": it.get("CreationTime", ""),
                "pay_type": it.get("PayType", ""),
            })
        return out

    def describe_db_instance(self, db_instance_id: str, region_id: str | None = None) -> dict:
        self.require(Capability.RDS)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._rds("DescribeDBInstanceAttribute", {
            "RegionId": region, "DBInstanceId": db_instance_id,
        }, region=region)
        items = resp.get("Items", {}).get("DBInstanceAttribute", [])
        if not items:
            raise ProviderError(3104, f"未找到 RDS 实例：{db_instance_id}", 502)
        it = items[0]
        return {
            "id": it.get("DBInstanceId", ""),
            "name": it.get("DBInstanceDescription") or it.get("DBInstanceId", ""),
            "engine": it.get("Engine", ""),
            "engine_version": it.get("EngineVersion", ""),
            "status": it.get("DBInstanceStatus", ""),
            "instance_class": it.get("DBInstanceClass", ""),
            "memory": it.get("DBInstanceMemory"),  # 单位 MB
            "storage": it.get("DBInstanceStorage"),  # 单位 GB
            "connection": it.get("ConnectionString", ""),
            "port": it.get("Port", ""),
            "region": it.get("RegionId", "") or region,
            "creation_time": it.get("CreationTime", ""),
            "pay_type": it.get("PayType", ""),
            "zone": it.get("ZoneId", ""),
            "vpc_id": it.get("VPCId", ""),
            "vswitch_id": it.get("VSwitchId", ""),
            "security_group_ids": ",".join(
                str(s) for s in (it.get("SecurityGroupIds") or {}).get("SecurityGroupId", [])
            ),
            "security_ip_list": it.get("SecurityIPList", ""),
            "max_connections": it.get("MaxConnections"),
            "max_iops": it.get("MaxIOPS"),
            "category": it.get("Category", ""),
            "db_instance_type": it.get("DBInstanceType", ""),
            "lock_mode": it.get("LockMode", ""),
            "lock_reason": it.get("LockReason", ""),
        }

    def list_db_databases(self, db_instance_id: str, region_id: str | None = None) -> list[dict]:
        self.require(Capability.RDS)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._rds("DescribeDatabases", {
            "RegionId": region, "DBInstanceId": db_instance_id,
        }, region=region)
        out = []
        for db in resp.get("Databases", {}).get("Database", []):
            out.append({
                "name": db.get("DBName", ""),
                "status": db.get("DBStatus", ""),
                "description": db.get("DBDescription", ""),
            })
        return out

    def list_db_accounts(self, db_instance_id: str, region_id: str | None = None) -> list[dict]:
        self.require(Capability.RDS)
        region = region_id or self.credentials.get("region_id") or ""
        resp = self._rds("DescribeAccounts", {
            "RegionId": region, "DBInstanceId": db_instance_id,
        }, region=region)
        out = []
        for acc in resp.get("Accounts", {}).get("DBInstanceAccount", []):
            out.append({
                "name": acc.get("AccountName", ""),
                "status": acc.get("AccountStatus", ""),
                "type": acc.get("AccountType", ""),
            })
        return out

    # ---------------- 全局流量监控聚合 ----------------
    def get_all_instances_metrics(self, hours: int = 6, region_id: str | None = None) -> dict:
        """聚合该地域所有实例的监控指标：逐台调 CMS，最多前 20 台，单台失败跳过。"""
        self.require(Capability.MONITORING)
        hours = max(1, min(hours, 72))
        instances = self.list_instances(region_id)[:20]
        per_instance: list[dict] = []
        total_in = 0.0
        total_out = 0.0
        latest_time = ""
        for inst in instances:
            try:
                charts = self.get_instance_metrics(inst.id, hours, region_id=region_id)
            except Exception as exc:
                log.warning("阿里云实例 %s 指标聚合跳过: %s", inst.id, exc)
                continue
            per_instance.append({
                "instance_id": inst.id,
                "instance_name": inst.name,
                "metrics": charts,
            })
            for c in charts:
                pts = c.get("points") or []
                if not pts:
                    continue
                last = pts[-1]
                try:
                    v = float(last.get("value") or 0)
                except (TypeError, ValueError):
                    continue
                if c.get("metric") == "internet_in":
                    total_in += v
                elif c.get("metric") == "internet_out":
                    total_out += v
                t = last.get("time") or ""
                if t > latest_time:
                    latest_time = t
        return {
            "instances": per_instance,
            "summary": {
                "total_in_bps": total_in,
                "total_out_bps": total_out,
                "time": latest_time,
            },
        }


register(AliyunProvider)
