"""测试公共辅助：临时 SQLite 库 + TestClient 工厂。

所有测试只碰临时库，绝不碰 backend/data 下的真实库。
"""
import os
import tempfile
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import models
from app.db.base import Base


class TempDB:
    """一块用完即删的临时库：建表 + 种子租户。"""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="zy-panel-test-")
        self.path = os.path.join(self._tmp.name, "test.db")
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)
        db = self.Session()
        try:
            # 种子租户：1=OCI（对齐真实库租户 1 迪拜），2=阿里云
            db.add(models.Tenant(
                id=1, name="测试-OCI", provider="oci",
                tenancy_ocid="ocid1.tenancy.oc1..test",
                user_ocid="ocid1.user.oc1..test",
                fingerprint="00:11:22:33", private_key_ciphertext="test",
            ))
            db.add(models.Tenant(
                id=2, name="测试-阿里云", provider="aliyun",
                tenancy_ocid="", user_ocid="", fingerprint="",
                private_key_ciphertext="test",
            ))
            db.commit()
        finally:
            db.close()

    def session(self):
        return self.Session()

    def close(self):
        self.engine.dispose()
        self._tmp.cleanup()


def fake_user():
    """绕过 JWT：路由只用 user.id 写审计。"""
    return SimpleNamespace(id=1, username="admin")


class FakeComputeClient:
    """假 compute client：记录最后一次 launch 入参，返回假 OCID。"""

    def __init__(self, instance_id="ocid1.instance.oc1..fake123"):
        self.instance_id = instance_id
        self.last_details = None
        self.calls = 0

    def launch_instance(self, details):
        self.calls += 1
        self.last_details = details
        return SimpleNamespace(data=SimpleNamespace(id=self.instance_id))


class FakeBlockstorageClient:
    """假 blockstorage client：get_boot_volume 返回指定 AD 的卷。"""

    def __init__(self, availability_domain="AD-1", *, not_found=False):
        self.availability_domain = availability_domain
        self.not_found = not_found
        self.calls = 0

    def get_boot_volume(self, boot_volume_id):
        from oci.exceptions import ServiceError

        self.calls += 1
        if self.not_found:
            raise ServiceError(404, "NotFound", {}, "boot volume not found")
        return SimpleNamespace(
            data=SimpleNamespace(id=boot_volume_id,
                                 availability_domain=self.availability_domain))
