"""build_launch_details 全分支单测（共享组装函数）。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v
"""
import unittest

import oci

from app.services.instance_create_service import InstanceCreateSpec, build_launch_details


def base(**over):
    kw = dict(compartment_id="ocid1.compartment.oc1..c",
              availability_domain="AD-1",
              shape="VM.Standard.E2.1",
              subnet_id="ocid1.subnet.oc1..s",
              image_id="ocid1.image.oc1..img")
    kw.update(over)
    return InstanceCreateSpec(**kw)


class TestImageMode(unittest.TestCase):
    def test_source_is_image_and_top_level_image_id_kept(self):
        d = build_launch_details(base())
        self.assertIsInstance(d.source_details,
                              oci.core.models.InstanceSourceViaImageDetails)
        self.assertEqual(d.source_details.image_id, "ocid1.image.oc1..img")
        self.assertEqual(d.image_id, "ocid1.image.oc1..img")

    def test_boot_volume_size_passthrough(self):
        d = build_launch_details(base(boot_volume_size_in_gbs=100))
        self.assertEqual(d.source_details.boot_volume_size_in_gbs, 100)

    def test_boot_volume_size_none_by_default(self):
        d = build_launch_details(base())
        self.assertIsNone(d.source_details.boot_volume_size_in_gbs)


class TestBootVolumeMode(unittest.TestCase):
    def test_source_is_boot_volume(self):
        d = build_launch_details(base(boot_volume_id="ocid1.bootvolume.oc1..bv"))
        self.assertIsInstance(d.source_details,
                              oci.core.models.InstanceSourceViaBootVolumeDetails)
        self.assertEqual(d.source_details.boot_volume_id, "ocid1.bootvolume.oc1..bv")

    def test_boot_volume_mode_has_no_top_level_image_id(self):
        d = build_launch_details(base(boot_volume_id="ocid1.bootvolume.oc1..bv"))
        self.assertIsNone(d.image_id)

    def test_boot_volume_mode_ignores_boot_volume_size(self):
        # 引导卷模式下 boot_volume_size_in_gbs 不应进入任何参数
        d = build_launch_details(base(boot_volume_id="ocid1.bootvolume.oc1..bv",
                                      boot_volume_size_in_gbs=200))
        self.assertIsInstance(d.source_details,
                              oci.core.models.InstanceSourceViaBootVolumeDetails)
        self.assertFalse(hasattr(d.source_details, "boot_volume_size_in_gbs")
                         and d.source_details.boot_volume_size_in_gbs is not None)
        self.assertIsNone(d.image_id)

    def test_boot_volume_takes_priority_over_image(self):
        d = build_launch_details(base(boot_volume_id="ocid1.bootvolume.oc1..bv"))
        self.assertIsInstance(d.source_details,
                              oci.core.models.InstanceSourceViaBootVolumeDetails)


class TestShapeConfig(unittest.TestCase):
    def test_flex_with_both_gets_shape_config(self):
        d = build_launch_details(base(shape="VM.Standard.A1.Flex",
                                      ocpus=2, memory_in_gbs=12))
        self.assertIsNotNone(d.shape_config)
        self.assertEqual(d.shape_config.ocpus, 2)
        self.assertEqual(d.shape_config.memory_in_gbs, 12)

    def test_flex_missing_memory_has_no_shape_config(self):
        d = build_launch_details(base(shape="VM.Standard.A1.Flex", ocpus=2))
        self.assertIsNone(d.shape_config)

    def test_flex_missing_ocpus_has_no_shape_config(self):
        d = build_launch_details(base(shape="VM.Standard.A1.Flex", memory_in_gbs=12))
        self.assertIsNone(d.shape_config)

    def test_non_flex_without_ocpus_has_no_shape_config(self):
        d = build_launch_details(base())
        self.assertIsNone(d.shape_config)

    def test_non_flex_with_both_still_gets_shape_config(self):
        # 组装层不按 shape 名过滤，只看 ocpus+memory 是否齐全
        d = build_launch_details(base(ocpus=1, memory_in_gbs=8))
        self.assertIsNotNone(d.shape_config)
        self.assertEqual(d.shape_config.ocpus, 1)


class TestSshMetadata(unittest.TestCase):
    def test_ssh_key_present(self):
        d = build_launch_details(base(ssh_public_key="ssh-rsa AAAAB3test"))
        self.assertEqual(d.metadata, {"ssh_authorized_keys": "ssh-rsa AAAAB3test"})

    def test_ssh_key_none_has_no_metadata(self):
        d = build_launch_details(base(ssh_public_key=None))
        self.assertIsNone(d.metadata)

    def test_ssh_key_empty_has_no_metadata(self):
        d = build_launch_details(base(ssh_public_key=""))
        self.assertIsNone(d.metadata)


class TestDisplayName(unittest.TestCase):
    def test_empty_display_name_stays_empty(self):
        # 默认名 panel-YYYYMMDD-HHMM 由路由层生成，组装层不兜底
        d = build_launch_details(base(display_name=""))
        self.assertEqual(d.display_name, "")

    def test_display_name_truncated_to_255(self):
        d = build_launch_details(base(display_name="n" * 300))
        self.assertEqual(len(d.display_name), 255)

    def test_vnic_defaults_to_display_name(self):
        d = build_launch_details(base(display_name="my-vm"))
        self.assertEqual(d.create_vnic_details.display_name, "my-vm")

    def test_vnic_explicit_name_used(self):
        d = build_launch_details(base(display_name="my-vm-1",
                                     vnic_display_name="my-vm"))
        self.assertEqual(d.display_name, "my-vm-1")
        self.assertEqual(d.create_vnic_details.display_name, "my-vm")

    def test_vnic_display_name_truncated_to_255(self):
        d = build_launch_details(base(display_name="n" * 300,
                                     vnic_display_name="v" * 300))
        self.assertEqual(len(d.create_vnic_details.display_name), 255)


class TestVnic(unittest.TestCase):
    def test_assign_public_ip_false(self):
        d = build_launch_details(base(assign_public_ip=False))
        self.assertFalse(d.create_vnic_details.assign_public_ip)

    def test_assign_public_ip_default_true(self):
        d = build_launch_details(base())
        self.assertTrue(d.create_vnic_details.assign_public_ip)

    def test_subnet_id_passthrough(self):
        d = build_launch_details(base())
        self.assertEqual(d.create_vnic_details.subnet_id, "ocid1.subnet.oc1..s")


if __name__ == "__main__":
    unittest.main()
