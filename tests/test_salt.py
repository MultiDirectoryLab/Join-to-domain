import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mdjoin.runtime import Context
from mdjoin.salt import _confirm, configure


class SaltTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ctx = Context(self.root)
        self.ctx.backup_dir = self.root / "backup"
        self.ctx.log = Mock()
        self.client = Mock(ip="192.0.2.1")
        self.guid = "d0380146-ff03-442b-ba0e-ed52f27d988e"
        self.client.guid.return_value = self.guid
        self.client.salt_key.return_value = "ba:fa:81"
        self.client.salt_accept.side_effect = lambda guid, connected: self.assertTrue(
            connected()
        )
        self.base = self.root / "etc/salt"
        self.conf = self.base / "minion.d"
        self.conf.mkdir(parents=True)
        (self.root / "etc/os-release").write_text("ID=altlinux\n")
        run = self.ctx.run

        def fake_run(args, **kwargs):
            if "ActiveState" in args:
                return subprocess.CompletedProcess(args, 0, "inactive\n")
            if args[0] == "cp":
                return run(args, **kwargs)
            return subprocess.CompletedProcess(
                args, int(args[0] == "pgrep"), "local: True\n"
            )

        self.ctx.run = Mock(side_effect=fake_run)
        for stub in (
            patch("mdjoin.salt.time.sleep"),
            patch("mdjoin.salt.shutil.which", return_value="cmd"),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def join(self):
        return configure(
            self.ctx, self.client, "pc", "example.org", "cn=pc,dc=example,dc=org"
        )

    def test_enterprise_and_rollback(self):
        old = "2baf607b-68c0-41af-a7ea-6df2f44327db"
        (self.base / "minion_id").write_text(old)
        previous = "master:\n  - old\n  - other\nid: old\nkey:\n  id: nested\n"
        local = self.conf / "other.conf"
        local.write_text(previous)
        self.assertEqual(self.join(), self.guid)
        dropin = self.root / "etc/systemd/system/salt-minion.service.d/override.conf"
        self.assertIn("KillMode=control-group", dropin.read_text())
        self.client.salt_delete.assert_called_once_with(old)
        self.assertEqual(local.read_text(), "key:\n  id: nested\n")
        self.assertIn("master: 192.0.2.1", (self.conf / "master.conf").read_text())
        self.assertIn("pkg: pkg", (self.conf / "pkg_provider.conf").read_text())
        self.assertIn("startup_states: highstate", (self.base / "minion").read_text())
        self.assertIn("state.highstate", (self.conf / "schedule.conf").read_text())
        launcher = self.root / "usr/local/bin/md-gpupdate"
        self.assertTrue(launcher.is_symlink())
        compile(launcher.read_text(), "md-gpupdate", "exec")
        self.ctx.restore()
        self.assertFalse(launcher.is_symlink())
        self.assertEqual(local.read_text(), previous)
        self.assertEqual((self.base / "minion_id").read_text(), old)

    def test_invalid_fingerprint_does_not_change_system(self):
        self.client.salt_key.return_value = "ab:cd\nid: test"
        with self.assertRaises(ValueError):
            self.join()
        self.ctx.run.assert_not_called()

    def test_unconfirmed_connection(self):
        self.ctx.run.side_effect = None
        self.ctx.run.return_value = subprocess.CompletedProcess([], 0, "local: False\n")
        self.assertFalse(_confirm(self.ctx, self.client.ip))

    def test_dry_run(self):
        self.ctx.dry_run = True
        self.join()
        self.ctx.run.assert_not_called()
        self.client.salt_key.assert_not_called()
