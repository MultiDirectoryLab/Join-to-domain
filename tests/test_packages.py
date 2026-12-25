import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mdjoin.packages import Packages


class PackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "etc").mkdir()
        self.ctx = SimpleNamespace(
            root=root,
            assets=root / "files",
            dry_run=False,
            run=Mock(return_value=subprocess.CompletedProcess([], 0, "")),
            log=Mock(),
            phase=Mock(),
            progress=Mock(),
        )
        self.which = patch("mdjoin.packages.shutil.which", side_effect=lambda cmd: cmd)
        self.which.start()
        self.addCleanup(self.which.stop)

    def packages(self, release):
        (self.ctx.root / "etc/os-release").write_text("ID=" + release + "\n")
        return Packages(self.ctx)

    def test_platforms(self):
        for distro in ("debian", "ubuntu", "astra", 'other\nID_LIKE="ubuntu debian"'):
            pkg = self.packages(distro)
            self.assertEqual(pkg.manager, "apt-get")
            self.assertIn("krb5-user", pkg.required())
            self.assertNotIn("dnsutils", pkg.required())
        for distro in ("fedora", "rocky", "rhel", "almalinux", "centos", "redos"):
            pkg = self.packages(distro)
            self.assertEqual(pkg.manager, "dnf")
            self.assertIn("krb5-workstation", pkg.required())
        self.assertIn("sssd-dbus", self.packages("astra\nVARIANT_ID=se").required())
        with self.assertRaises(RuntimeError):
            self.packages("unknown").required()

    def test_alt_and_missing_dns(self):
        with patch("mdjoin.packages.shutil.which", side_effect=lambda c: c != "dig"):
            for distro in ("altlinux", 'other\nID_LIKE="sisyphus"'):
                pkg = self.packages(distro)
                self.assertEqual(pkg.manager, "apt-get")
                self.assertIn("krb5-kinit", pkg.required())
                self.assertIn("bind-utils", pkg.required())
                self.assertNotIn("krb5-workstation", pkg.required())
            self.assertIn("dnsutils", self.packages("debian").required())

    def test_dry_run(self):
        self.ctx.dry_run = True
        pkg = self.packages("ubuntu")
        pkg.install()
        pkg.remove()
        self.ctx.run.assert_not_called()
        self.assertFalse(pkg.state.exists())

    def test_record_and_remove_only_owned_packages(self):
        pkg = self.packages("ubuntu")
        before, after = {"sssd"}, {"sssd", "sudo", "oddjob", "libpam-modules"}
        with patch.object(pkg, "_snapshot", side_effect=[before, after, after, after]):
            pkg.install("community")
            pkg.install("community")
        self.assertEqual(pkg._read("install.env"), {"EDITION=community", "WITH_SALT=0"})
        self.ctx.run.reset_mock()
        pkg.remove()
        self.assertEqual(
            self.ctx.run.call_args_list[0][0][0], ["apt-get", "purge", "-y", "oddjob"]
        )
        self.assertEqual(pkg._read("packages-to-remove.list"), {"oddjob"})

    def test_join_blocks_package_removal(self):
        pkg = self.packages("debian")
        state = self.ctx.root / "etc/MultiDirectory/state/join.env"
        state.parent.mkdir(parents=True)
        state.touch()
        with self.assertRaises(RuntimeError):
            pkg.remove()
        self.ctx.run.assert_not_called()

    def test_alt_newer_minion_requires_compatibility(self):
        pkg = self.packages("altlinux")
        self.ctx.run.return_value.stdout = "1"
        with self.assertRaises(RuntimeError):
            pkg._skip_newer_alt("salt-minion", "0:2", "0:1")
        with patch.object(pkg, "_has_unit", return_value=True):
            self.assertTrue(pkg._skip_newer_alt("salt-minion", "0:2", "0:1"))
        self.ctx.run.assert_called_with(
            [
                "salt-call",
                "--local",
                "--retcode-passthrough",
                "sys.list_functions",
                "pkg",
            ]
        )

    def test_alt_no_fallback_to_rpm(self):
        pkg = self.packages("altlinux")
        folder = self.ctx.assets / "rpm"
        folder.mkdir(parents=True)
        (folder / "minion.rpm").touch()
        self.ctx.run.side_effect = subprocess.CalledProcessError(1, ["apt-get"])
        info = patch.object(pkg, "_rpm_info", return_value=("salt-minion", "0:1", ""))
        with info, self.assertRaises(subprocess.CalledProcessError):
            pkg._install_local("apt-get")
        self.assertEqual(self.ctx.run.call_count, 1)
