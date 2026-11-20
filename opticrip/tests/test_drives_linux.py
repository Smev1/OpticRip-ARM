"""Linux optical-drive enumeration.

Every test builds a fake ``/sys/block`` and redirects ``drives.PLATFORM``, so
the suite needs neither a drive nor root.
"""

import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from opticrip import drives
from opticrip.drives import DriveInfo
from opticrip.engine import Engine
from opticrip.robot import RobotWriter
from opticrip.settings import JsonBackend, Settings


def make_sysfs_drive(root: Path, name="sr0", size=1024, vendor="PIONEER",
                     model="BD-RW   BDR-UD04", rev="1.14", serial="ABC123",
                     device_type="5") -> Path:
    base = root / name
    (base / "device").mkdir(parents=True)
    (base / "size").write_text(f"{size}\n")
    (base / "device" / "type").write_text(f"{device_type}\n")
    (base / "device" / "vendor").write_text(f"{vendor}\n")
    (base / "device" / "model").write_text(f"{model}\n")
    (base / "device" / "rev").write_text(f"{rev}\n")
    (base / "device" / "serial").write_text(f"{serial}\n")
    return base


class LinuxDriveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sys_block = self.root / "sys"
        self.sys_block.mkdir()
        patcher = mock.patch.multiple(
            drives, PLATFORM="linux", SYS_BLOCK=self.sys_block,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    # -- helpers ------------------------------------------------------
    def mounted(self, name="disc", marker="VIDEO_TS"):
        root = self.root / name
        root.mkdir()
        if marker == "VIDEO_TS":
            (root / "VIDEO_TS").mkdir()
            (root / "VIDEO_TS" / "VIDEO_TS.IFO").write_bytes(b"ifo")
        elif marker == "BDMV":
            (root / "BDMV").mkdir()
            (root / "BDMV" / "index.bdmv").write_bytes(b"index")
        return root

    def probe(self, device="/dev/sr0", mounts=None):
        table = {} if mounts is None else mounts
        with mock.patch.object(drives, "_mount_table", return_value=table), \
                mock.patch.object(drives, "_blkid", return_value="MOVIE"):
            return drives.probe_linux_drive(device, 0)

    # -- enumeration --------------------------------------------------
    def test_enumerates_optical_devices_only_in_device_order(self):
        for name in ("sr0", "sr1", "sr2", "sr10", "sda"):
            make_sysfs_drive(self.sys_block, name=name)
        self.assertEqual(
            drives._linux_devices(),
            ["/dev/sr0", "/dev/sr1", "/dev/sr2", "/dev/sr10"],
        )

    def test_non_cdrom_type_is_ignored(self):
        make_sysfs_drive(self.sys_block, name="sr0", device_type="0")
        self.assertEqual(drives._linux_devices(), [])

    def test_missing_sysfs_yields_no_drives(self):
        with mock.patch.object(drives, "SYS_BLOCK", self.root / "absent"):
            self.assertEqual(drives.enumerate_drives(), [])

    def test_enumerate_drives_returns_linux_probes(self):
        make_sysfs_drive(self.sys_block, name="sr0", size=0)
        found = drives.enumerate_drives()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].device, "/dev/sr0")
        self.assertEqual(found[0].index, 0)

    def test_non_linux_non_windows_platform_returns_nothing(self):
        with mock.patch.object(drives, "PLATFORM", "darwin"):
            self.assertEqual(drives.enumerate_drives(), [])

    # -- descriptor and media ----------------------------------------
    def test_reads_drive_descriptor(self):
        make_sysfs_drive(self.sys_block)
        info = self.probe()
        self.assertEqual(info.vendor, "PIONEER")
        self.assertEqual(info.product, "BD-RW   BDR-UD04")
        self.assertEqual(info.revision, "1.14")
        self.assertEqual(info.serial, "ABC123")
        self.assertEqual(info.name, "PIONEER BD-RW   BDR-UD04 1.14 ABC123")

    def test_empty_drive_is_not_present_and_has_no_path(self):
        make_sysfs_drive(self.sys_block, size=0)
        info = self.probe()
        self.assertFalse(info.present)
        self.assertEqual(info.path, "")
        self.assertEqual(info.state, 256)
        self.assertEqual(info.slot_visible, 0)

    def test_dvd_media_is_classified(self):
        make_sysfs_drive(self.sys_block)
        media = self.mounted()
        info = self.probe(mounts={"/dev/sr0": str(media)})
        self.assertTrue(info.present)
        self.assertEqual(info.path, str(media))
        self.assertEqual(info.media_kind, "DVD")
        self.assertEqual(info.media_flags, 1)
        self.assertEqual(info.label, "MOVIE")
        self.assertGreater(info.capacity, 0)

    def test_bluray_media_is_classified(self):
        make_sysfs_drive(self.sys_block)
        media = self.mounted(marker="BDMV")
        info = self.probe(mounts={"/dev/sr0": str(media)})
        self.assertEqual(info.media_kind, "Blu-ray")
        self.assertEqual(info.media_flags, 4)

    # -- mounting -----------------------------------------------------
    def test_unmounted_disc_is_mounted_readonly(self):
        make_sysfs_drive(self.sys_block)
        media = self.mounted()
        with mock.patch.object(drives, "_mount_readonly", return_value=str(media)) as mount:
            info = self.probe(mounts={})
        mount.assert_called_once_with("/dev/sr0")
        self.assertEqual(info.path, str(media))
        self.assertEqual(info.media_kind, "DVD")

    def test_mount_readonly_registers_target_for_cleanup(self):
        def fake_run(command, **kwargs):
            Path(command[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(drives.subprocess, "run", side_effect=fake_run):
            target = drives._mount_readonly("/dev/sr0")
        self.addCleanup(drives._TEMP_MOUNTS.clear)
        self.addCleanup(shutil.rmtree, target, True)
        self.assertTrue(target)
        self.assertIn(target, drives._TEMP_MOUNTS)

    def test_failed_mount_removes_target_directory(self):
        created = {}

        def fake_run(command, **kwargs):
            created["target"] = command[-1]
            return subprocess.CompletedProcess(command, 32, "", "mount failed")

        with mock.patch.object(drives.subprocess, "run", side_effect=fake_run):
            self.assertEqual(drives._mount_readonly("/dev/sr0"), "")
        self.assertFalse(Path(created["target"]).exists())

    def test_missing_mount_command_is_not_fatal(self):
        with mock.patch.object(drives.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(drives._mount_readonly("/dev/sr0"), "")

    def test_eject_without_device_returns_false(self):
        with mock.patch.object(drives.os, "open", side_effect=OSError):
            self.assertFalse(drives.eject("/dev/sr0"))

    # -- slots --------------------------------------------------------
    def test_find_drive_matches_device_path(self):
        make_sysfs_drive(self.sys_block, size=0)
        self.assertEqual(drives.find_drive("/dev/sr0").device, "/dev/sr0")
        self.assertIsNone(drives.find_drive("/dev/sr9"))

    def test_slots_are_padded_to_sixteen(self):
        make_sysfs_drive(self.sys_block, size=0)
        slots = drives.drive_slots()
        self.assertEqual(len(slots), 16)
        self.assertIsNotNone(slots[0])
        self.assertIsNone(slots[1])


class OpenDiscWithoutMountTests(unittest.TestCase):
    """A present drive with no mount point must fail as 5010, not crash."""

    def test_disc_open_without_mount_point_reports_5010(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(JsonBackend(Path(tmp) / "settings.json"))
            stream = io.StringIO()
            engine = Engine(RobotWriter(stream), settings)
            slots = [DriveInfo(index=0, device="/dev/sr0", path="", present=True)]
            slots.extend([None] * 15)
            with mock.patch.object(engine, "_slots", return_value=slots):
                result = engine.open_source("disc:0")
            self.assertIsNone(result.disc)
            self.assertIn("MSG:5010", stream.getvalue())
            self.assertIn("TCOUNT:0", stream.getvalue())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
