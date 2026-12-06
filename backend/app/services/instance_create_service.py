"""OCI 创建实例共享组装：由 SnatchTask 配置或新建实例接口共用。

原实现在 workers/snatch_worker.py 的 _build_launch_details，
抽取到此以便 POST /api/v1/instances/oci 直接创建实例时复用同一份
LaunchInstanceDetails 组装逻辑（引导卷优先 / 镜像模式兼容旧版 SDK /
display_name 截断 / Flex shape_config / SSH 密钥 metadata）。
"""
from dataclasses import dataclass

import oci


@dataclass
class InstanceCreateSpec:
    """与 ORM 解耦的创建实例入参。"""

    compartment_id: str
    availability_domain: str
    shape: str
    subnet_id: str
    image_id: str = ""
    boot_volume_id: str = ""
    ocpus: float | None = None
    memory_in_gbs: float | None = None
    display_name: str = ""
    # VNIC 显示名：默认同实例名；抢机流程里实例名带 "-N" 后缀而 VNIC 名不带
    vnic_display_name: str | None = None
    assign_public_ip: bool = True
    ssh_public_key: str | None = None
    # 仅镜像模式生效：新建引导卷大小（GB）；引导卷模式忽略
    boot_volume_size_in_gbs: int | None = None


def build_launch_details(spec: InstanceCreateSpec) -> "oci.core.models.LaunchInstanceDetails":
    """由创建配置构建 OCI 创建实例参数。

    启动源二选一：boot_volume_id（现有引导卷，系统盘数据保留）优先，
    否则用 image_id 从镜像新建。
    """
    boot_volume_id = spec.boot_volume_id or ""
    if boot_volume_id:
        source_details = oci.core.models.InstanceSourceViaBootVolumeDetails(
            boot_volume_id=boot_volume_id
        )
    else:
        source_kwargs: dict = {"image_id": spec.image_id}
        if spec.boot_volume_size_in_gbs is not None:
            source_kwargs["boot_volume_size_in_gbs"] = spec.boot_volume_size_in_gbs
        source_details = oci.core.models.InstanceSourceViaImageDetails(**source_kwargs)
    display_name = (spec.display_name or "")[:255]
    vnic_details = oci.core.models.CreateVnicDetails(
        subnet_id=spec.subnet_id,
        assign_public_ip=bool(spec.assign_public_ip),
        display_name=(spec.vnic_display_name or display_name)[:255],
    )
    kwargs: dict = {
        "availability_domain": spec.availability_domain,
        "compartment_id": spec.compartment_id,
        "display_name": display_name,
        "shape": spec.shape,
        "source_details": source_details,
        "create_vnic_details": vnic_details,
    }
    # 镜像模式保留顶层 image_id 兼容旧版 SDK；引导卷模式不需要
    if not boot_volume_id:
        kwargs["image_id"] = spec.image_id  # 兼容旧版 SDK；主要通过 source_details 传递
    if spec.ocpus is not None and spec.memory_in_gbs is not None:
        kwargs["shape_config"] = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=spec.ocpus, memory_in_gbs=spec.memory_in_gbs
        )
    if spec.ssh_public_key:
        kwargs["metadata"] = {"ssh_authorized_keys": spec.ssh_public_key}
    # 部分 SDK 版本 LaunchInstanceDetails 不接受 image_id 顶层参数，防御性剔除
    try:
        return oci.core.models.LaunchInstanceDetails(**kwargs)
    except TypeError:
        kwargs.pop("image_id", None)
        return oci.core.models.LaunchInstanceDetails(**kwargs)
