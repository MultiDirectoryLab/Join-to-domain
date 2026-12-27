import subprocess
import tempfile
import unittest
from pathlib import Path

from mdjoin.runtime import Context
from mdjoin.transaction import (
    SSH_CONFIG,
    disable_sockets,
    generations,
    transaction,
    unwind,
)


class ServiceContext(Context):
    def __init__(self, root):
        super().__init__(root)
        self.calls = []
        self.units = {}
        self.active_ssh = None
        self.sshd_status = 0
        self.sshd_checks = []

    def run(self, args, check=True, **kwargs):
        self.calls.append(args)
        if args[0] == "cp":
            return super().run(args, check=check, **kwargs)
        status = 0
        output = ""
        if args[:2] == ["systemctl", "show"]:
            enabled = self.units.get(args[2])
            if enabled:
                output = f"LoadState=loaded\nUnitFileState={enabled}\nActiveState=inactive\n"
            else:
                output = "LoadState=not-found\n"
        elif args[:2] == ["systemctl", "is-active"]:
            status = int(args[-1] != self.active_ssh)
        elif args == ["sshd", "-t"]:
            self.sshd_checks.append((self.root / SSH_CONFIG).read_text())
            status = self.sshd_status
        elif args[0] != "systemctl":
            raise AssertionError(args)
        result = subprocess.CompletedProcess(args, status, stdout=output)
        if check:
            result.check_returncode()
        return result


class ServiceRollbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ctx = ServiceContext(Path(temporary.name))

    def record_ssh_change(self):
        path = self.ctx.root / SSH_CONFIG
        path.parent.mkdir(parents=True)
        path.write_text("before")
        with transaction(self.ctx):
            self.ctx.write(path, "during membership")
        self.ctx.calls.clear()
        return path

    def test_reload_only_active_ssh_using_restored_configuration(self):
        path = self.record_ssh_change()
        self.ctx.active_ssh = "ssh.service"

        unwind(self.ctx)

        self.assertEqual(path.read_text(), "before")
        self.assertEqual(self.ctx.sshd_checks, ["before"])
        self.assertIn(["systemctl", "reload", "ssh.service"], self.ctx.calls)
        self.assertNotIn(["systemctl", "reload", "sshd.service"], self.ctx.calls)

    def test_failed_validation_does_not_reload_ssh(self):
        self.record_ssh_change()
        self.ctx.active_ssh = "sshd.service"
        self.ctx.sshd_status = 1

        with self.assertRaises(subprocess.CalledProcessError):
            unwind(self.ctx)

        self.assertTrue(generations(self.ctx))
        self.assertNotIn(["systemctl", "reload", "sshd.service"], self.ctx.calls)

    def test_restore_runtime_enablement_and_preserve_runtime_mask(self):
        self.ctx.units = {
            "sssd.service": "enabled-runtime",
            "sssd-nss.socket": "enabled-runtime",
            "sssd-pam.socket": "masked-runtime",
        }
        with transaction(self.ctx):
            (self.ctx.backup_dir / "configured").touch()
            disable_sockets(self.ctx)
        self.assertIn(
            ["systemctl", "disable", "--runtime", "sssd-nss.socket"], self.ctx.calls
        )
        self.assertNotIn(["systemctl", "mask", "sssd-pam.socket"], self.ctx.calls)
        self.ctx.calls.clear()

        unwind(self.ctx)

        for unit in ("sssd.service", "sssd-nss.socket"):
            self.assertLess(
                self.ctx.calls.index(["systemctl", "disable", unit]),
                self.ctx.calls.index(["systemctl", "enable", "--runtime", unit]),
            )
        self.assertIn(
            ["systemctl", "mask", "--runtime", "sssd-pam.socket"], self.ctx.calls
        )

    def test_cleanup_transaction_rolls_back_without_recording_membership(self):
        path = self.ctx.root / "example.conf"
        path.write_text("before")
        with self.assertRaises(RuntimeError), transaction(self.ctx, retain=False):
            self.ctx.write(path, "failed cleanup")
            raise RuntimeError("cleanup failed")
        self.assertEqual(path.read_text(), "before")

        with transaction(self.ctx, retain=False):
            self.ctx.write(path, "after cleanup")
        self.assertEqual(path.read_text(), "after cleanup")
        self.assertEqual(generations(self.ctx), [])
        self.assertFalse((self.ctx.backup_dir.parent / "pending").exists())
