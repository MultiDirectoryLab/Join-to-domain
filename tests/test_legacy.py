import tempfile
import unittest
from pathlib import Path

from mdjoin.legacy import manifest


class LegacyManifestTests(unittest.TestCase):
    def test_imported_leave_reapplies_bash_dns_dropins(self):
        import subprocess
        from unittest.mock import patch

        from mdjoin.legacy import import_snapshot
        from mdjoin.runtime import Context
        from mdjoin.transaction import restore

        with tempfile.TemporaryDirectory() as directory:
            ctx = Context(Path(directory))
            root = ctx.root
            source = root / "etc/MultiDirectory/backups/join-test"
            source.mkdir(parents=True)
            dropins = (
                "etc/netplan/00-multidirectory-dns.yaml",
                "etc/systemd/network/20-wired.network.d/00-multidirectory-dns.conf",
            )
            for name in dropins:
                path = root / name
                path.parent.mkdir(parents=True)
                path.write_text("# Managed by MULTIDIRECTORY DNS\n")
            unrelated = root / "etc/systemd/network/21-other.network.d/00-multidirectory-dns.conf"
            unrelated.parent.mkdir()
            unrelated.write_text("# Local configuration\n")

            def command(args):
                if args in (["netplan", "apply"], ["networkctl", "reload"]):
                    self.assertTrue(all(not (root / name).exists() for name in dropins))
                return subprocess.CompletedProcess(args, 0, stdout="")

            with patch.object(ctx, "run", side_effect=command) as execute:
                snapshot = import_snapshot(ctx, source, {})
                restore(ctx, snapshot)
                execute.assert_any_call(["netplan", "apply"])
                execute.assert_any_call(["networkctl", "reload"])
            self.assertTrue(unrelated.is_file())

    def test_primary_snapshot_survives_damaged_secondary_state(self):
        import subprocess
        from unittest.mock import patch

        from mdjoin.legacy import recover
        from mdjoin.runtime import Context
        from mdjoin.state import status

        for interrupted in (True, False):
            with self.subTest(interrupted=interrupted), tempfile.TemporaryDirectory() as directory:
                ctx = Context(Path(directory))
                base = ctx.root / "etc/MultiDirectory"
                state = base / "state"
                state.mkdir(parents=True)
                kind = "rejoin" if interrupted else "join"
                backup = base / "backups" / (kind + "-test")
                original = backup / "files/etc/hosts"
                original.parent.mkdir(parents=True)
                original.write_text("before")
                (backup / "manifest.env").write_text(
                    "BACKUP_VERSION=1\nFILE_ETC_HOSTS_PATH=/etc/hosts\n"
                    "FILE_ETC_HOSTS_EXISTED=1\nFILE_ETC_HOSTS_BACKUP=files/etc/hosts\n"
                )
                target = ctx.root / "etc/hosts"
                target.write_text("after")
                (state / "join.env").write_text('DOMAIN="unfinished\n')
                prefix = "active" if interrupted else "original"
                (state / (prefix + "-backup")).write_text(
                    f"/etc/MultiDirectory/backups/{kind}-test\n"
                )
                if interrupted:
                    (state / "transaction.env").write_text('OPERATION_BACKUP="unfinished\n')
                self.assertEqual(status(ctx)["state"], "interrupted" if interrupted else "invalid")
                run = ctx.run

                def command(args):
                    return run(args) if args[0] == "cp" else subprocess.CompletedProcess(args, 0)

                with patch.object(ctx, "run", side_effect=command):
                    self.assertTrue(recover(ctx))
                self.assertEqual(target.read_text(), "before")
                self.assertFalse((state / (prefix + "-backup")).exists())

    def test_alt_import_restores_runtime_without_replacing_resolvconf_output(self):
        import json
        import subprocess
        from unittest.mock import patch

        from mdjoin.legacy import import_snapshot
        from mdjoin.runtime import Context
        from mdjoin.transaction import restore

        with tempfile.TemporaryDirectory() as directory:
            ctx = Context(Path(directory))
            root = ctx.root
            base = root / "etc/MultiDirectory"
            source = base / "backups/join-test"
            iface = Path("/etc/net/ifaces/en1/resolv.conf")
            unit = Path("/etc/systemd/system/multidirectory-dns-en1.service")
            resolver = root / "etc/resolv.conf"
            old_dns = "nameserver 192.0.2.2\n"
            old_iface = source / "files/etc/net/ifaces/en1/resolv.conf"
            old_iface.parent.mkdir(parents=True)
            old_iface.write_text(old_dns)
            resolver.write_text("resolvconf manages this file\n")
            snapshot = source / "alt-dns/en1"
            snapshot.mkdir(parents=True)
            (snapshot / "runtime.existed").write_text("1\n")
            (snapshot / "runtime.conf").write_text(old_dns)
            (snapshot / "service.enabled").write_text("not-found\n")
            (snapshot / "service.active").write_text("inactive\n")
            (source / "alt-hostname.env").write_text(
                'ALT_RUNTIME_HOSTNAME="before"\nALT_NM_HOSTNAME="stored"\n'
            )
            interface = root / iface.relative_to("/")
            interface.parent.mkdir(parents=True)
            interface.write_text("nameserver 192.0.2.3\n")
            unit_file = root / unit.relative_to("/")
            unit_file.parent.mkdir(parents=True)
            unit_file.write_text("managed")
            run = ctx.run

            def command(args, **kwargs):
                if args[0] == "cp":
                    return run(args, **kwargs)
                if args[:2] == ["systemctl", "stop"] or args[:3] == ["systemctl", "--quiet", "disable"]:
                    self.assertTrue(unit_file.is_file())
                if args[:3] == ["resolvconf", "-x", "-a"]:
                    self.assertFalse(unit_file.exists())
                output = {
                    ("systemctl", "is-active", unit.name): "active\n",
                    ("resolvconf", "-i"): "en1.multidirectory\n",
                    ("resolvconf", "-l", "en1.multidirectory"): old_dns,
                    ("hostname",): "before\n",
                }.get(tuple(args), "")
                return subprocess.CompletedProcess(args, 0, stdout=output)

            records = {iface: old_iface.relative_to(source), unit: None, Path("/etc/resolv.conf"): None}
            with patch.object(ctx, "run", side_effect=command) as execute:
                migrated = import_snapshot(ctx, source, records)
                metadata = json.loads((migrated / "dns-runtime.json").read_text())
                self.assertEqual(metadata["unit:multidirectory-dns-en1.service"], ["not-found", "inactive"])
                restore(ctx, migrated)
                execute.assert_any_call(["resolvconf", "-x", "-a", "en1.multidirectory"], input=old_dns)
                execute.assert_any_call(["nmcli", "general", "hostname", "stored"])
                execute.assert_any_call(["hostname", "before"])
                calls = [call.args[0] for call in execute.call_args_list]
                self.assertEqual(calls.count(["systemctl", "stop", unit.name]), 1)
                self.assertEqual(calls.count(["systemctl", "--quiet", "disable", unit.name]), 1)
            self.assertEqual(resolver.read_text(), "resolvconf manages this file\n")
            self.assertEqual(interface.read_text(), old_dns)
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
