import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mdjoin import domain, transaction
from mdjoin.__main__ import MENU, main
from mdjoin.runtime import Context
from mdjoin.state import parse, status


class Local(Context):
    def run(self, args, **kwargs):
        if args[0] == "cp":
            return super().run(args, **kwargs)
        if args[0] in ("systemctl", "sshd"):
            return subprocess.CompletedProcess(
                args, 0, "LoadState=loaded\nUnitFileState=enabled\nActiveState=active\n"
            )
        raise AssertionError(args)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = Local(Path(tmp.name))
        self.path = self.ctx.root / "etc/krb5.conf"
        self.path.parent.mkdir()
        self.path.write_text("before")

    def test_abort(self):
        link = self.path.parent / "link"
        link.symlink_to(self.path)
        with self.assertRaises(KeyboardInterrupt), transaction.transaction(self.ctx):
            self.ctx.write(link, "new")
            self.ctx.write(self.path, "after")
            self.ctx.write(self.path, "twice")
            raise KeyboardInterrupt
        self.assertEqual(self.path.read_text(), "before")
        self.assertTrue(link.is_symlink())
        self.assertFalse(transaction.generations(self.ctx))

    def test_resume(self):
        with transaction.transaction(self.ctx):
            self.ctx.write(self.path, "new")
        base = transaction.folder(self.ctx)
        (base / "pending").write_text(self.ctx.backup_dir.name)
        (base / "index.json").write_text("[]")
        self.assertEqual(status(self.ctx)["state"], "interrupted")
        transaction.recover(Local(self.ctx.root))
        self.assertEqual(self.path.read_text(), "before")

    def test_legacy(self):
        data = parse('export DOMAIN="example.org"\nDOMAIN=wrong\nHOSTNAME=pc\n')
        self.assertEqual(data["DOMAIN"], "example.org")
        state = self.ctx.root / "etc/MultiDirectory/state/join.env"
        state.parent.mkdir(parents=True)
        state.write_text(domain.serialize(dict(data, PASSWORD="ignored")))
        self.assertNotIn("password", status(self.ctx))
        with self.assertRaises(RuntimeError):
            domain.connect(self.ctx, "join", None)

    @patch("mdjoin.domain.authenticate")
    @patch("mdjoin.domain.pam.configure")
    @patch("mdjoin.domain.config.preflight")
    @patch("mdjoin.domain.config.configure")
    @patch("mdjoin.domain.Packages")
    @patch("mdjoin.domain.DNS")
    @patch("mdjoin.domain.Client")
    def test_join_rejoin_leave(self, api, dns, packages, configure, *_):
        packages.return_value.missing.return_value = []
        client = api.return_value
        client.host = client.ip = "192.0.2.1"
        client.domain.return_value = "example.org"
        client.controller.return_value = "dc.example.org"
        client.ensure_computer.return_value = "cn=pc,cn=computers,dc=example,dc=org"
        client.service_info.return_value = {
            "domain_ldap_name": "example.org",
            "md_edition": "community",
            "md_dns_servers": [client.ip],
        }
        dns.return_value.prompt_hostname.return_value = "pc"
        dns.return_value.prompt.return_value = []
        configure.side_effect = lambda ctx, *a: ctx.write(self.path, "joined")
        domain.connect(self.ctx, "join", client.host)
        self.assertEqual(status(self.ctx)["domain"], "example.org")
        client.service_info.return_value["md_edition"] = "enterprise"
        with self.assertRaises(RuntimeError):
            domain.connect(self.ctx, "rejoin", None)
        self.assertEqual(self.path.read_text(), "joined")
        client.service_info.return_value["md_edition"] = "community"
        domain.connect(self.ctx, "rejoin", None)
        domain.renew(self.ctx)
        self.assertEqual(len(transaction.generations(self.ctx)), 3)
        with patch.object(transaction, "restore", wraps=transaction.restore) as restore:
            domain.leave(self.ctx)
            self.assertEqual(
                [call.kwargs["resume"] for call in restore.call_args_list],
                [False, False, True],
            )
        client.set_enabled.assert_called_once()
        self.assertEqual(self.path.read_text(), "before")
        self.assertEqual(status(self.ctx)["state"], "no_record")

    @patch("sys.stdout", new_callable=io.StringIO)
    @patch("subprocess.call")
    @patch("subprocess.run")
    def test_dry(self, run, call, out):
        for action in MENU:
            with patch("mdjoin.__main__.Packages"):
                self.assertEqual(main([action, "--dry-run", "--native"]), 0)
        run.assert_not_called()
        call.assert_not_called()

    def test_switch_verifies_dns_before_unwind(self):
        with (
            patch("mdjoin.domain.saved", return_value={"DOMAIN": "old.example.org"}),
            patch("mdjoin.domain.generations", return_value=["old"]),
            patch("mdjoin.domain.config.preflight"),
            patch("mdjoin.domain.Packages") as packages,
            patch("mdjoin.domain.Client") as api,
            patch("mdjoin.domain.authenticate"),
            patch("mdjoin.domain.DNS") as dns,
            patch("mdjoin.domain.unwind") as unwind,
        ):
            packages.return_value.missing.return_value = []
            client = api.return_value
            client.domain.return_value = "new.example.org"
            client.service_info.return_value = {
                "domain_ldap_name": "new.example.org",
                "md_edition": "community",
                "md_dns_servers": ["192.0.2.1"],
            }
            dns.return_value.check_srv.return_value = False
            with self.assertRaisesRegex(RuntimeError, "DNS verification"):
                domain.connect(self.ctx, "join", "new.example.org")
            unwind.assert_not_called()
            client.install_certificate.assert_called_once_with(probe=True)

    def test_alt_packaged_sssd_default(self):
        path = self.ctx.root / "etc/sssd/sssd.conf"
        path.parent.mkdir(parents=True)
        path.write_text("[sssd]\nservices = nss, pam\nuser = _sssd\n")
        with patch("mdjoin.domain.Packages") as packages, patch.object(self.ctx, "run") as run:
            packages.return_value.alt = True
            responses = [
                subprocess.CompletedProcess([], 0, stdout="inactive\n"),
                subprocess.CompletedProcess([], 0, stdout="sssd"),
                subprocess.CompletedProcess([], 0, stdout=""),
            ]
            run.side_effect = responses
            self.assertTrue(domain.is_alt_sssd_default(self.ctx, path, packages.return_value))
            run.side_effect = responses[:2] + [
                subprocess.CompletedProcess([], 1, stdout="S.5....T. c /etc/sssd/sssd.conf"),
            ]
            self.assertFalse(domain.is_alt_sssd_default(self.ctx, path, packages.return_value))
            path.write_text("[sssd]\ndomains = example.org\n[domain/example.org]\n")
            run.side_effect = responses
            self.assertFalse(domain.is_alt_sssd_default(self.ctx, path, packages.return_value))

    def test_leave_offers_local_cleanup_when_api_is_unreachable(self):
        fields = {"API_HOST": "example.org", "DOMAIN": "example.org"}
        with patch("mdjoin.domain.saved", return_value=fields), patch(
            "mdjoin.domain.Client", side_effect=ConnectionRefusedError()
        ), patch("mdjoin.domain.unwind") as unwind, patch(
            "mdjoin.domain.authenticate"
        ) as authenticate:
            with patch("builtins.input", return_value="no"):
                with self.assertRaisesRegex(RuntimeError, "Cancelled"):
                    domain.leave(self.ctx)
            unwind.assert_not_called()
            with patch("builtins.input", return_value="LEAVE"):
                domain.leave(self.ctx)
            unwind.assert_called_once_with(self.ctx)
            authenticate.assert_not_called()

    def test_leave_restarts_active_salt_when_computer_disable_fails(self):
        fields = {
            "API_HOST": "example.org",
            "DOMAIN": "example.org",
            "HOSTNAME": "node",
            "COMPUTER_DN": "cn=node,dc=example,dc=org",
            "SALT_MINION_ID": "node",
        }
        with patch("mdjoin.domain.saved", return_value=fields), patch(
            "mdjoin.domain.Client"
        ) as api, patch("mdjoin.domain.authenticate"), patch(
            "mdjoin.domain.unwind"
        ) as unwind, patch.object(self.ctx, "run", wraps=self.ctx.run) as run:
            client = api.return_value
            client.domain.return_value = "example.org"
            client.set_enabled.side_effect = RuntimeError("LDAP update failed")
            with self.assertRaisesRegex(RuntimeError, "LDAP update failed"):
                domain.leave(self.ctx)
            run.assert_any_call(["systemctl", "start", "salt-minion.service"], check=False)
            unwind.assert_not_called()
