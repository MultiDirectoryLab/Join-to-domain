"""API regression coverage with a local TLS peer and synthetic MD responses."""

import shutil
import socket
import ssl
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

from mdjoin.api import ApiError, Client
from mdjoin.runtime import Context


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.ctx = Mock(dry_run=False)
        self.client = Client(self.ctx, "dc.example.org", "192.0.2.1")

    def test_domain_ignores_controller(self):
        self.client.search = Mock(
            return_value={
                "search_result": [
                    {
                        "partial_attributes": [
                            {"type": "dnsHostName", "vals": ["dc.example.org"]},
                            {
                                "name": "DefaultNamingContext",
                                "values": ["DC=EXAMPLE, DC=ORG"],
                            },
                        ]
                    }
                ]
            }
        )
        self.assertEqual(self.client.domain(), "example.org")

    def test_service_versions(self):
        client = self.client
        client._json = Mock(
            side_effect=[
                {"info": {"title": "MultiDirectory", "version": "v3.3.0e-1"}},
                {},
                ApiError("/system/service_info", 404),
                {"info": {"title": "MultiDirectory", "version": "3.3.1-f"}},
                ApiError("/system/service_info", 404),
            ]
        )
        self.assertIsNone(client.service_info())
        self.assertIsNone(client.service_info())
        with self.assertRaises(ApiError):
            client.service_info()

    @patch("mdjoin.api.socket.gethostbyaddr", return_value=("dc.other.org", [], []))
    def test_controller_priority_and_domain_boundaries(self, reverse):
        client = Client(self.ctx, "192.0.2.1")
        client._json = Mock(side_effect=ApiError("/dns/zone", 403))
        client.search = Mock(
            return_value={
                "dnsHostName": "DC2.example.org.",
                "defaultNamingContext": "dc=example,dc=org",
            }
        )
        domain = client.domain()
        self.assertEqual(client.controller(client.ip, domain), "dc2.example.org")
        reverse.assert_not_called()
        client._root_host = "notexample.org"
        self.assertIsNone(client.controller(client.ip, domain))
        self.assertEqual(
            client.controller(client.ip, domain, "dc3.example.org"), "dc3.example.org"
        )

    def test_discovery_validates_external_data(self):
        client = self.client
        for domain in ("example.org\ninjected", "127.0.0.1", "invalid", "a..b"):
            client._json = Mock(
                return_value={"md_edition": "Enterprise", "domain_ldap_name": domain}
            )
            with self.assertRaises(ValueError):
                client.service_info(["192.0.2.2"])
        client._json = Mock(
            return_value={"md_edition": "Community", "domain_ldap_name": "EXAMPLE.ORG"}
        )
        self.assertEqual(client.service_info(["192.0.2.1"])["md_edition"], "community")

    def test_soa_requires_answer_and_udp(self):
        valid = (
            ";; status: NOERROR,\n;; ANSWER SECTION:\n"
            "example.org. 3600 IN SOA ns.example.org. hostmaster.example.org.\n"
            ";; Query time: 23 msec"
        )
        result = Mock(returncode=0, stdout=valid)
        self.ctx.run.side_effect = [
            Mock(returncode=0, stdout=valid.replace("ANSWER", "AUTHORITY")),
            Mock(returncode=0, stdout=";; flags: qr tc;"),
            result,
            *([Mock(returncode=124, stdout=""), result] * 3),
        ]
        args = ("192.0.2.1", "example.org", float("inf"))
        self.assertIsNone(self.client._probe(*args))
        self.assertEqual(self.client._probe(*args), 23)
        self.assertIsNone(self.client._probe(*args))

    def test_cookie_and_login(self):
        headers = Message()
        headers["Set-Cookie"] = "id=test; HttpOnly; Secure"
        self.client._request = Mock(return_value=(200, headers, b""))
        self.client.login("user", "fake")
        self.assertEqual(self.client._cookie, "test")
        self.client._request.assert_called_with("/auth/me")
        self.client._request.return_value = (200, Message(), b"")
        with self.assertRaises(RuntimeError):
            self.client.login("user", "fake")
        self.assertFalse(self.client._cookie)

    def test_duplicate_accounts_and_flags(self):
        row = {
            "object_name": "cn=test,dc=example,dc=org",
            "userAccountControl": ["4354"],
        }
        self.client.search = Mock(return_value={"search_result": [row, row]})
        self.client._request = Mock()
        with self.assertRaises(RuntimeError):
            self.client.ensure_computer("test", "example.org")
        self.client._request.assert_not_called()
        self.client.search.return_value = {"search_result": [row]}
        self.client.ensure_computer("test", "example.org")
        payload = self.client._request.call_args[0][2]
        self.assertEqual(payload[0]["changes"][0]["modification"]["vals"], ["4352"])

    def test_edition_specific_keytab(self):
        request = self.client._request = Mock(return_value=(200, {}, b"\x05\x02test"))
        self.client.keytab(["host/test"], "enterprise", "EXAMPLE.ORG")
        request.assert_called_once_with(
            "/kerberos/ktadd",
            "POST",
            {"names": ["host/test"], "is_rand_key": True},
            binary=True,
        )
        self.client.keytab(["host/test"], "community", "EXAMPLE.ORG")
        request.assert_called_with(
            "/kerberos/ktadd", "POST", ["host/test@EXAMPLE.ORG"], binary=True
        )
        request.return_value = (200, {}, b"not a keytab")
        with self.assertRaises(ValueError):
            self.client.keytab(["host/test"], "community", "EXAMPLE.ORG")

    def test_dry_run_blocks_changes(self):
        self.ctx.dry_run = True
        with self.assertRaises(RuntimeError):
            self.client.salt_delete("7c7a727a-d1db-4100-bd70-db3246be3817")

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_probe_verifies_tls_and_sends_request_over_pinned_socket(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
            cert = str(Path(tmp) / "cert")
            key = str(Path(tmp) / "key")
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    key,
                    "-out",
                    cert,
                    "-days",
                    "1",
                    "-subj",
                    "/CN=dc.example.org",
                    "-addext",
                    "subjectAltName=DNS:dc.example.org",
                ],
                check=True,
                capture_output=True,
            )
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(cert, key)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(4)
            requests = []

            def serve():
                for index in range(3):
                    with server.wrap_socket(
                        listener.accept()[0], server_side=True
                    ) as conn:
                        conn.settimeout(4)
                        if index == 2:
                            requests.append(conn.recv(4096))
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
                            )

            worker = Thread(target=serve, daemon=True)
            worker.start()
            connect = socket.create_connection
            client = Client(Context(root=tmp), "dc.example.org", "127.0.0.1")
            with patch(
                "mdjoin.api.socket.create_connection",
                side_effect=lambda addr, timeout: connect(
                    listener.getsockname(), timeout
                ),
            ):
                client.install_certificate(probe=True)
                self.assertEqual(client._json("/openapi.json"), {})
            worker.join(5)
            self.assertIn(b"GET /api/openapi.json HTTP/1.1", requests[0])
            self.assertIn(b"Host: dc.example.org", requests[0])
            self.assertFalse((Path(tmp) / "etc").exists())
