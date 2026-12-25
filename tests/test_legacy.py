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
