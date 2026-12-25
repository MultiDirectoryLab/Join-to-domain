import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mdjoin.config import configure
from mdjoin.runtime import Context


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.etc = self.root / "etc"
        self.etc.mkdir()
        (self.etc / "os-release").write_text("ID=debian\n")
        self.ctx = Context(self.root)
        self.ctx.backup_dir = self.root / "backup"
        self.ctx.run = Mock(
            return_value=Mock(
                stdout=(
                    "KVNO Principal\n1 host/pc@EXAMPLE.ORG\n2 host/PC.example.org@EXAMPLE.ORG\n"
                )
            )
        )
        self.args = (self.ctx, "pc", "example.org", ["192.0.2.1"], b"\x05\x02test")

    @patch("mdjoin.config.shutil.which", return_value="/usr/bin/test")
    def test_configuration_with_isolated_credentials(self, _):
        principal = configure(*self.args)
        self.assertEqual(principal, "host/PC.example.org@EXAMPLE.ORG")
        sssd = self.etc / "sssd/sssd.conf"
        self.assertIn("ldap_sasl_authid = " + principal, sssd.read_text())
        self.assertIn("ldap_uri = ldap://example.org", sssd.read_text())
        self.assertIn("ldap_search_base = dc=example,dc=org", sssd.read_text())
        self.assertNotIn("__", sssd.read_text())
        self.assertIn(
            "default_realm = EXAMPLE.ORG", (self.etc / "krb5.conf").read_text()
        )
        self.assertTrue((self.etc / "ssh/sshd_config.d/ssh_md.conf").exists())
        self.assertTrue((self.etc / "profile.d/multidirectory-prompt.sh").exists())
        for path, mode in (
            ("sssd/sssd.conf", 0o600),
            ("krb5.keytab", 0o600),
            ("sudoers.d/domain-admins", 0o440),
        ):
            self.assertEqual((self.etc / path).stat().st_mode & 0o777, mode)
        calls = {
            args[0][0]: (args[0], kwargs)
            for args, kwargs in self.ctx.run.call_args_list
        }
        self.assertEqual(calls["kvno"][0][1], "ldap/example.org@EXAMPLE.ORG")
        self.assertIn("GSS-SPNEGO", calls["ldapwhoami"][0])
        env = calls["kinit"][1]["env"]
        self.assertTrue(env["KRB5CCNAME"].startswith("FILE:"))
        self.assertFalse(Path(env["LDAPCONF"]).exists())
        self.ctx.restore()
        self.assertFalse(sssd.exists())

    def test_existing_snippets_preserved(self):
        snippet = self.etc / "sssd/conf.d/local.conf"
        snippet.parent.mkdir(parents=True)
        snippet.write_text("custom")
        with self.assertRaises(RuntimeError):
            configure(*self.args)
        self.assertEqual(snippet.read_text(), "custom")
        self.assertFalse((self.etc / "krb5.conf").exists())

    def test_astra_se_parsec(self):
        (self.etc / "os-release").write_text("ID=astra\nVARIANT_ID=se\n")
        f = self.etc / "parsec/mswitch.conf"
        f.parent.mkdir()
        f.write_text("mac: files\nmic: files\nother: files\n")
        snippet = self.etc / "sssd/conf.d/local.conf"
        snippet.parent.mkdir(parents=True)
        snippet.write_text("custom")
        configure(*self.args)
        self.assertIn("[ifp]", (self.etc / "sssd/sssd.conf").read_text())
        self.assertEqual(snippet.read_text(), "custom")
        self.assertEqual(
            f.read_text(), "other: files\nmac: sssd\naudit: sssd\nmic: sssd\n"
        )

    def test_unrelated_principal_aborts_before_sssd(self):
        self.ctx.run.return_value.stdout = "1 host/other@EXAMPLE.ORG"
        with self.assertRaises(ValueError):
            configure(self.ctx, "pc", "example.org", [], self.args[-1])
        self.assertFalse((self.etc / "sssd/sssd.conf").exists())
        self.ctx.restore()
        self.assertFalse((self.etc / "krb5.keytab").exists())
