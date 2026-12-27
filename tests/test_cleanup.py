import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mdjoin import cleanup
from mdjoin.runtime import Context
from mdjoin.transaction import generations


class CleanupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ctx = Context(self.root)

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def fake_system(self, args, check=True, **kwargs):
        if args[0] == "cp":
            return Context.run(self.ctx, args, check=check, **kwargs)
        if args[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(args, 0, "LoadState=not-found\n")
        if args[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(args, 3, "")
        if args == ["systemctl", "daemon-reload"]:
            return subprocess.CompletedProcess(args, 0, "")
        self.fail(f"Unexpected command: {args}")

    def test_partial_cleanup_keeps_recovery_copy_without_adopting_membership(self):
        config = "etc/systemd/resolved.conf.d/MultiDirectory.conf"
        managed = self.write(config, "[Resolve]\nDNS=\nDNS=192.0.2.1\n")
        other = self.write("etc/systemd/resolved.conf.d/other.conf", "DNS=1.1.1.1")
        marker = self.write("etc/MultiDirectory/state/active-backup", "invalid pointer")
        nss = self.write("etc/nsswitch.conf", "passwd: files sss\n")
        with patch.object(self.ctx, "run", side_effect=self.fake_system):
            self.assertTrue(cleanup.detect(self.ctx))
            self.assertTrue(cleanup.recover(self.ctx))
        self.assertFalse(managed.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(other.read_text(), "DNS=1.1.1.1")
        self.assertEqual(nss.read_text(), "passwd: files sss\n")
        self.assertEqual(generations(self.ctx), [])
        backup = self.ctx.backup_dir
        self.assertEqual((backup / "files" / config).read_text(), "[Resolve]\nDNS=\nDNS=192.0.2.1\n")
        self.assertIn([config, True], json.loads((backup / "files.json").read_text()))

    def test_unrelated_host_is_untouched(self):
        sssd = self.write("etc/sssd/sssd.conf", "[domain/foreign]\nid_provider=ad\n")
        keytab = self.write("etc/krb5.keytab", "foreign keytab")
        with patch.object(self.ctx, "run") as run:
            self.assertFalse(cleanup.detect(self.ctx))
            self.assertFalse(cleanup.recover(self.ctx))
        run.assert_not_called()
        self.assertTrue(sssd.exists())
        self.assertTrue(keytab.exists())

    def test_ambiguous_sssd_with_marker_requires_manual_recovery(self):
        marker = self.write("etc/MultiDirectory/state/rollback-in-progress", "")
        sssd = self.write("etc/sssd/sssd.conf", "[domain/foreign]\nid_provider=ad\n")
        with patch.object(self.ctx, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "attributed"):
                cleanup.recover(self.ctx)
        run.assert_not_called()
        self.assertTrue(marker.exists())
        self.assertTrue(sssd.exists())

    def test_dry_run_does_not_create_backup_or_remove_anything(self):
        path = self.write("etc/MultiDirectory/state/rollback-in-progress", "")
        self.ctx.dry_run = True
        self.assertFalse(cleanup.recover(self.ctx))
        self.assertTrue(path.exists())
        self.assertIsNone(self.ctx.backup_dir)

    def join_signature(self):
        domain = "example.org"
        values = {
            "DOMAIN": domain, "REALM": domain.upper(), "KDC": domain,
            "KADMIN": domain, "URI": "ldap://" + domain,
            "LDAP_SEARCH_BASE": "dc=example,dc=org",
            "LDAP_USER_BASE": "dc=example,dc=org",
            "LDAP_GROUP_BASE": "dc=example,dc=org",
            "LDAP_SASL_AUTHID": "host/node@example.org",
        }
        paths = []
        for source, dest in (
            ("sssd.conf.d/default-sssd.conf", "etc/sssd/sssd.conf"),
            ("krb5.conf", "etc/krb5.conf"),
        ):
            content = (self.ctx.assets / source).read_text()
            for key, value in values.items():
                content = content.replace(f"__{key}__", value)
            paths.append(self.write(dest, content))
        self.write("etc/hostname", "node\n")
        return paths

    def test_removes_matching_keytab_and_restores_no_authentication_files(self):
        sssd, kerberos = self.join_signature()
        keytab = self.write("etc/krb5.keytab", "mock keytab")
        pam = self.write("etc/pam.d/common-auth", "auth sufficient pam_unix.so\n")

        def command(args, check=True, **kwargs):
            if args[0] == "klist":
                return subprocess.CompletedProcess(args, 0, "   1 host/node@EXAMPLE.ORG\n")
            return self.fake_system(args, check, **kwargs)

        with patch.object(self.ctx, "run", side_effect=command):
            self.assertTrue(cleanup.recover(self.ctx))
        for path in (sssd, kerberos, keytab):
            self.assertFalse(path.exists())
        self.assertEqual(pam.read_text(), "auth sufficient pam_unix.so\n")

    def test_leaves_potentially_shared_keytab_untouched(self):
        sssd, _ = self.join_signature()
        keytab = self.write("etc/krb5.keytab", "mock keytab")
        content = " 1 host/node@EXAMPLE.ORG\n 2 http/node@EXAMPLE.ORG\n"
        with patch.object(
            self.ctx, "run", return_value=subprocess.CompletedProcess([], 0, content),
        ):
            with self.assertRaisesRegex(RuntimeError, "distinguish"):
                cleanup.recover(self.ctx)
        self.assertTrue(sssd.exists())
        self.assertTrue(keytab.exists())
        self.assertIsNone(self.ctx.backup_dir)
