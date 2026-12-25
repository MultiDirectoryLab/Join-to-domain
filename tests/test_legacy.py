import tempfile
import unittest
from pathlib import Path

from mdjoin.legacy import manifest


class LegacyManifestTests(unittest.TestCase):
    def test_reads_version_one_without_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "manifest.env"
            saved = root / "files/etc/hosts"
            saved.parent.mkdir(parents=True)
            saved.touch()
            data = (
                "BACKUP_VERSION=1\nFILE_ETC_HOSTS_PATH=/etc/hosts\n"
                "FILE_ETC_HOSTS_EXISTED=1\nFILE_ETC_HOSTS_BACKUP=files/etc/hosts\n"
            )
            source.write_text(data)
            self.assertEqual(manifest(source), {Path("/etc/hosts"): Path("files/etc/hosts")})
            source.write_text(data.replace("files/etc/hosts", "../../etc/hosts"))
            with self.assertRaises(ValueError):
                manifest(source)

    def test_import_and_unwind(self):
        import subprocess
        from unittest.mock import patch

        from mdjoin.legacy import adopt
        from mdjoin.runtime import Context
        from mdjoin.transaction import unwind

        with tempfile.TemporaryDirectory() as directory:
            ctx = Context(Path(directory))
            base = ctx.root / "etc/MultiDirectory"
            state = base / "state"
            state.mkdir(parents=True)
            snapshot = base / "backups/join-test"
            original = snapshot / "files/etc/hosts"
            original.parent.mkdir(parents=True)
            original.write_text("before")
            hosts = ctx.root / "etc/hosts"
            hosts.write_text("after")
            (state / "join.env").write_text("DOMAIN=example.org\n")
            (state / "original-backup").write_text("/etc/MultiDirectory/backups/join-test\n")
            (snapshot / "manifest.env").write_text(
                "BACKUP_VERSION=1\nFILE_ETC_HOSTS_PATH=/etc/hosts\n"
                "FILE_ETC_HOSTS_EXISTED=1\nFILE_ETC_HOSTS_BACKUP=files/etc/hosts\n"
            )
            (state / "networkmanager-dns.env").write_text(
                'CONNECTION_UUID="943f123f-2bc7-3864-8180-0c3bba42682f"\n'
                'IPV4_DNS=""\nIPV4_IGNORE_AUTO_DNS="no"\nIPV4_DNS_PRIORITY="0"\n'
                'IPV6_IGNORE_AUTO_DNS="no"\n'
            )
            run = ctx.run

            def command(args):
                return run(args) if args[0] == "cp" else subprocess.CompletedProcess(args, 0)

            with patch.object(ctx, "run", side_effect=command):
                self.assertTrue(adopt(ctx))
                self.assertFalse(adopt(ctx))
                self.assertEqual(hosts.read_text(), "after")
                unwind(ctx)
            self.assertEqual(hosts.read_text(), "before")
            self.assertEqual(original.read_text(), "before")
            self.assertFalse((state / "join.env").exists())

    def test_flat_backup_and_broken_pointer(self):
        from mdjoin.legacy import locate
        from mdjoin.runtime import Context

        with tempfile.TemporaryDirectory() as directory:
            ctx = Context(Path(directory))
            state = ctx.root / "etc/MultiDirectory/state"
            (state / "backups").mkdir(parents=True)
            (state / "manifest").write_text("/etc/hosts\n/etc/krb5.keytab\n")
            (state / "original-backup").write_text("/etc/MultiDirectory/backups/join-missing\n")
            (state / "backups/__etc__hosts").write_text("original")
            source, records = locate(ctx)
            self.assertEqual(source, state)
            self.assertEqual(records[Path("/etc/hosts")], Path("backups/__etc__hosts"))
            self.assertIsNone(records[Path("/etc/krb5.keytab")])

    def test_interrupted_rejoin_uses_transaction_reference(self):
        import subprocess
        from unittest.mock import patch

        from mdjoin.legacy import recover
        from mdjoin.runtime import Context

        with tempfile.TemporaryDirectory() as directory:
            ctx = Context(Path(directory))
            base = ctx.root / "etc/MultiDirectory"
            state = base / "state"
            state.mkdir(parents=True)
            source = base / "backups/rejoin-test"
            old = source / "files/etc/hosts"
            old.parent.mkdir(parents=True)
            old.write_text("before rejoin")
            target = ctx.root / "etc/hosts"
            target.write_text("partial state")
            (source / "manifest.env").write_text(
                "BACKUP_VERSION=1\nFILE_ETC_HOSTS_PATH=/etc/hosts\n"
                "FILE_ETC_HOSTS_EXISTED=1\nFILE_ETC_HOSTS_BACKUP=files/etc/hosts\n"
            )
            (state / "join.env").write_text("DOMAIN=example.org\n")
            (state / "active-backup").write_text("/etc/MultiDirectory/backups/rejoin-missing\n")
            (state / "transaction.env").write_text(
                "OPERATION_BACKUP=/etc/MultiDirectory/backups/rejoin-test\n"
            )
            run = ctx.run

            def command(args):
                return run(args) if args[0] == "cp" else subprocess.CompletedProcess(args, 0)

            with patch.object(ctx, "run", side_effect=command):
                self.assertTrue(recover(ctx))
            self.assertEqual(target.read_text(), "before rejoin")
            self.assertTrue((state / "join.env").exists())
            self.assertFalse((state / "active-backup").exists())
