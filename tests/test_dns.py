import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mdjoin.dns import DNS, normalize_servers, valid_hostname
from mdjoin.runtime import Context


class DNSTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "etc").mkdir()
        self.ctx = Context(self.root)
        self.ctx.backup_dir = self.root / "backup"
        self.ctx.log = Mock()
        self.answers = {}
        self.ctx.run = Mock(side_effect=self.command)
        self.dns = DNS(self.ctx)

    def command(self, args, **kwargs):
        text = self.answers.get(" ".join(args), "")
        return subprocess.CompletedProcess(args, 0, stdout=text)

    def test_inputs(self):
        self.assertTrue(valid_hostname("pc-123"))
        for invalid in ("", "pc-", "123", "pc.lab", "x" * 16):
            self.assertFalse(valid_hostname(invalid))
        self.assertEqual(
            normalize_servers("10.0.0.1, 10.0.0.2"), ["10.0.0.1", "10.0.0.2"]
        )
        for invalid in ("10.0.0.1,", "10.0.0.300", "::1", "10.0.0.1 " * 4):
            with self.assertRaises(ValueError):
                normalize_servers(invalid)

    def test_static(self):
        path = self.dns.resolver
        path.write_text("search test\nnameserver 1.1.1.1\n")
        self.dns.configure("10.0.0.1")
        self.assertEqual(
            path.read_text(), "nameserver 10.0.0.1\nsearch test\nnameserver 1.1.1.1\n"
        )
        self.dns.configure("10.0.0.1", mode="explicit")
        self.assertEqual(path.read_text(), "nameserver 10.0.0.1\nsearch test\n")

    def test_managed(self):
        path = self.dns.resolver
        path.write_text("# Do not edit\n")
        with self.assertRaises(RuntimeError):
            self.dns.configure("10.0.0.1")
        path.unlink()
        path.symlink_to(self.root / "managed")
        with self.assertRaises(RuntimeError):
            self.dns.configure("10.0.0.1")

    def test_networkmanager(self):
        self.answers["ip -4 route get 10.0.0.1"] = "via 10.0.0.2 dev eth0"
        self.answers["nmcli -t -f UUID,DEVICE connection show --active"] = "uuid1:eth0"
        self.answers["nmcli -g ipv4.dns connection show uuid uuid1"] = "1.1.1.1"
        self.dns.configure("10.0.0.1")
        self.ctx.run.assert_any_call(
            [
                "nmcli",
                "connection",
                "modify",
                "uuid",
                "uuid1",
                "ipv4.dns",
                "10.0.0.1 1.1.1.1",
            ]
        )
        self.dns.restore()
        self.ctx.run.assert_any_call(["nmcli", "connection", "up", "uuid", "uuid1"])

    def test_srv(self):
        def response(*args, **kwargs):
            return args[2] + " 600 IN SRV 0 10 88 dc.test."

        with patch.object(self.dns, "_query", side_effect=response):
            self.assertTrue(self.dns.check_srv("example.test"))
        with patch.object(
            self.dns,
            "_query",
            return_value="_ldap._tcp.example.test. 1 IN SRV 0 10 389 dc.",
        ):
            self.assertFalse(self.dns.check_srv("example.test"))

    def test_alt(self):
        (self.root / "etc/os-release").write_text("ID=altlinux\n")
        iface = self.root / "etc/net/ifaces/en1"
        iface.mkdir(parents=True)
        self.answers["ip -4 route get 10.0.0.1"] = "dev en1"
        self.answers["hostname"] = "old"
        with patch.object(
            self.dns,
            "_runtime_source",
            side_effect=[None, "nameserver 10.0.0.1\n", None],
        ):
            self.dns.configure("10.0.0.1")
            self.assertEqual(
                (iface / "resolv.conf").read_text(), "nameserver 10.0.0.1\n"
            )
            self.dns.restore()
            self.ctx.run.assert_any_call(
                ["resolvconf", "-f", "-d", "en1.multidirectory"]
            )
            self.ctx.run.assert_any_call(["hostname", "old"])

    def test_netplan(self):
        self.answers["ip -4 route get 10.0.0.1"] = "dev eth0"
        self.answers["netplan generate --mapping eth0"] = (
            "id=test, backend=NetworkManager"
        )
        self.answers["netplan get ethernets.test"] = "dhcp4: yes"
        self.answers["netplan get ethernets.test.nameservers.addresses"] = "- 10.0.0.1"
        self.dns.configure("10.0.0.1")
        self.ctx.run.assert_any_call(["netplan", "apply"])

    def test_networkd(self):
        self.answers["ip -4 route get 10.0.0.1"] = "dev en1"
        self.answers["networkctl --no-pager status en1"] = (
            "Network File: /etc/10-static.network"
        )
        self.dns.configure("10.0.0.1")
        self.ctx.run.assert_any_call(["networkctl", "reconfigure", "en1"])

    def test_resolved(self):
        self.dns.resolver.symlink_to(self.root / "run/systemd/resolve/stub-resolv.conf")
        self.dns.configure("10.0.0.1")
        self.ctx.run.assert_any_call(
            ["systemctl", "restart", "systemd-resolved.service"]
        )

    def test_dry(self):
        self.ctx.dry_run = True
        self.dns.configure("10.0.0.1", "example.test")
        self.dns.hostname("pc1", "example.test")
        self.ctx.run.assert_not_called()
        self.assertFalse(self.dns.resolver.exists())

    def test_alt_prefers_networkd_for_its_managed_interface(self):
        (self.root / "etc/os-release").write_text("ID=altlinux\n")
        (self.root / "etc/net/ifaces/default").mkdir(parents=True)
        self.answers["ip -4 route get 10.0.0.1"] = "dev en1"
        self.answers["networkctl --no-pager status en1"] = (
            "Network File: /run/systemd/network/10-cloud-init.network"
        )
        with patch.object(self.dns, "_networkd") as networkd:
            self.dns.configure("10.0.0.1")
        networkd.assert_called_once_with(["10.0.0.1"], False, "en1", "10-cloud-init.network")
