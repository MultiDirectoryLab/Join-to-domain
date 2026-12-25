import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mdjoin.pam import configure, verify_restored
from mdjoin.runtime import Context


class PAMTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pam = self.root / "etc/pam.d"
        self.pam.mkdir(parents=True)
        self.nss = self.root / "etc/nsswitch.conf"
        self.release = self.root / "etc/os-release"
        self.ctx = Context(self.root)
        self.ctx.backup_dir = self.root / "backup"
        self.ctx.backup_dir.mkdir()

    def test_astra(self):
        self.release.write_text("ID=astra\nVARIANT_ID=se\n")
        for stack in ("auth", "account", "session", "password"):
            (self.pam / ("common-" + stack)).write_text(
                f"{stack} required pam_unix.so\n{stack} required pam_deny.so\n"
            )
        session = self.pam / "common-session"
        session.write_text("# session required pam_kiosk2.so\n")
        original = "passwd: files # sss\nsudoers: sss\nhosts: files dns\n"
        self.nss.write_text(original)
        with self.assertRaises(RuntimeError):
            configure(self.ctx)
        self.assertEqual(self.nss.read_text(), original)
        session.write_text("session required pam_kiosk2.so\n")
        configure(self.ctx)
        configure(self.ctx)
        self.assertEqual(session.read_text().count("pam_sss.so"), 1)
        self.assertIn("pam_kiosk2.so", session.read_text())
        self.assertIn("passwd: files sss # sss", self.nss.read_text())
        self.assertIn("sudoers: files", self.nss.read_text())
        self.assertIn("automount: files sss", self.nss.read_text())
        auth = (self.pam / "common-auth").read_text()
        self.assertLess(auth.index("pam_sss"), auth.index("pam_unix"))
        self.ctx.restore()
        self.assertEqual(self.nss.read_text(), original)
        self.assertEqual(session.read_text(), "session required pam_kiosk2.so\n")

    def test_debian(self):
        self.release.write_text("ID=debian\n")
        configure(self.ctx)
        self.assertEqual(
            (self.pam / "common-auth").read_bytes(),
            (self.ctx.assets / "pam.d/common-auth").read_bytes(),
        )
        self.ctx.restore()
        self.assertFalse(self.nss.exists())

    def test_alt(self):
        self.release.write_text("ID=altlinux\n")
        (self.pam / "login").write_text("original")
        configure(self.ctx)
        self.assertTrue((self.pam / "system-auth").is_file())
        self.assertFalse((self.pam / "gdm-password").exists())
        self.assertEqual(
            (self.pam / "login").read_bytes(),
            (self.ctx.assets / "pam.d/alt-login").read_bytes(),
        )

    @patch("mdjoin.pam.shutil.which", return_value="/usr/bin/authselect")
    def test_authselect(self, _which):
        self.release.write_text("ID=redos\n")
        self.ctx.run = Mock(return_value=Mock(returncode=0))
        self.nss.write_text("passwd: files sss\ngroup: files # sss")
        with self.assertRaises(RuntimeError):
            configure(self.ctx)
        self.nss.write_text("passwd: files sss\ngroup: files sss")
        configure(self.ctx)
        self.ctx.run.assert_any_call(
            ["authselect", "select", "sssd", "with-mkhomedir", "--force"]
        )
        verify_restored(self.ctx)
        self.ctx.run.assert_called_with(["authselect", "check"])
