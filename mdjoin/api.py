"""MultiDirectory HTTPS client. Credentials and keytabs never enter command lines."""

import hashlib
import json
import re
import shutil
import socket
import ssl
import time
from http.client import HTTPConnection, HTTPException
from http.cookies import SimpleCookie
from ipaddress import IPv4Address
from urllib.parse import urlencode
from uuid import UUID


class ApiError(RuntimeError):
    def __init__(self, path, status):
        super().__init__(f"MultiDirectory {path}: HTTP {status}")
        self.status = status


def _domain(value):
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (
        not isinstance(value, str)
        or len(value) > 253
        or not re.fullmatch(label + r"(?:\." + label + ")+", value.lower())
        or re.fullmatch(r"[0-9.]+", value)
    ):
        raise ValueError("Invalid MultiDirectory domain")
    return value.lower()


def _attribute(data, name):
    """Support flat and nested LDAP responses from different MD versions."""
    if isinstance(data, dict):
        fields = {k.lower(): v for k, v in data.items()}
        value = fields.get(name.lower())
        if str(fields.get("type") or fields.get("name")).lower() == name.lower():
            value = fields.get("vals") or fields.get("values")
        if isinstance(value, list):
            value = next(iter(value), None)
        if isinstance(value, (str, int)) and value != "":
            return str(value)
        data = list(data.values())
    if isinstance(data, list):
        for item in data:
            value = _attribute(item, name)
            if value:
                return value
    return ""


def _fingerprint(der):
    return ":".join(f"{n:02X}" for n in hashlib.sha256(der).digest())


class Client:
    def __init__(self, ctx, host, ip=None):
        self.ctx = ctx
        try:
            self.host = str(IPv4Address(host))
        except ValueError:
            self.host = _domain(host)
        self.ip = str(IPv4Address(ip or socket.gethostbyname(self.host)))
        self._tls = ssl.create_default_context()
        self._certificate = None
        self._cookie = ""
        self._root_host = ""

    def _connect(self, context, timeout=10):
        sock = socket.create_connection((self.ip, 443), timeout)
        try:
            return context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise

    @property
    def certificate(self):
        return self._certificate

    def install_certificate(self, probe=False, expected=None):
        # Retrieve the public certificate without ever sending credentials.
        discovery = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        discovery.check_hostname = False
        discovery.verify_mode = ssl.CERT_NONE
        with self._connect(discovery) as conn:
            der = conn.getpeercert(binary_form=True)
        if expected is not None and der != expected:
            raise ssl.SSLError("Verified controller certificate changed")
        pem = ssl.DER_cert_to_PEM_cert(der)
        trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        trust.load_verify_locations(cadata=pem)
        trust.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
        # A second handshake validates hostname, dates and chain before writing.
        with self._connect(trust) as conn:
            if conn.getpeercert(binary_form=True) != der:
                raise ssl.SSLError("TLS certificate changed during discovery")
            details = conn.getpeercert()
        self.ctx.log(
            f"TLS {self.host} ({self.ip}) SHA-256 {_fingerprint(der)} "
            f"{details.get('notBefore')} - {details.get('notAfter')}"
        )
        root = self.ctx.root
        alt = (root / "etc/altlinux-release").exists()
        directory = root / "usr/local/share/ca-certificates"
        deb = not alt and directory.is_dir() and shutil.which("update-ca-certificates")
        if not deb:
            directory = root / "etc/pki/ca-trust/source/anchors"
        path = directory / f"multidirectory-{self.host}.crt"
        previous = path.read_text() if path.is_file() else ""
        if previous:
            old = self.ctx.run(["openssl", "x509", "-in", str(path), "-outform", "PEM"])
            old_der = ssl.PEM_cert_to_DER_cert(old.stdout)
            if old_der != der:
                print(
                    f"Installed SHA-256: {_fingerprint(old_der)}\nReceived SHA-256: {_fingerprint(der)}"
                )
                if (
                    input("Доверять изменённому сертификату? (1 — да, 2 — отмена) ")
                    != "1"
                ):
                    raise RuntimeError("TLS certificate rejected")
        else:
            print(f"TLS {self.host} (TOFU) SHA-256: {_fingerprint(der)}")
        self._tls, self._certificate = trust, der
        if probe or self.ctx.dry_run:
            return
        if not deb and not alt:
            pem = self.ctx.run(
                ["openssl", "x509", "-addtrust", "serverAuth", "-trustout"], input=pem
            ).stdout
        if previous != pem:
            self.ctx.write(path, pem, 0o644)
        if previous != pem or alt:
            self.ctx.run(
                ["update-ca-certificates"] if deb else ["update-ca-trust", "extract"]
            )
        if alt:
            try:
                with self._connect(ssl.create_default_context()):
                    pass
            except ssl.SSLCertVerificationError:
                self.ctx.log(
                    "ALT system trust unavailable; using the pinned certificate"
                )

    def _request(
        self,
        path,
        method="GET",
        data=None,
        *,
        form=False,
        binary=False,
        timeout=30,
        allowed=(),
    ):
        if self.ctx.dry_run and method != "GET" and path != "/entry/search":
            raise RuntimeError("Remote action blocked in dry-run")
        headers = {
            "Host": self.host,
            "Accept": "application/octet-stream" if binary else "application/json",
        }
        if self._cookie:
            headers["Cookie"] = "id=" + self._cookie
        body = None
        if data is not None:
            headers["Content-Type"] = (
                "application/x-www-form-urlencoded" if form else "application/json"
            )
            body = (urlencode(data) if form else json.dumps(data)).encode()
        # HTTPConnection handles framing only. Never reconnect over cleartext.
        conn = HTTPConnection(self.host, 443)
        conn.auto_open = False
        try:
            conn.sock = self._connect(self._tls, 5 if timeout == 10 else 10)
            if self._certificate and conn.sock.getpeercert(True) != self._certificate:
                raise ssl.SSLError("MultiDirectory TLS certificate changed")
            conn.sock.settimeout(timeout)
            conn.request(method, "/api" + path, body, headers)
            with conn.getresponse() as response:
                status = response.status
                if status not in allowed and not 200 <= status < 300:
                    raise ApiError(path, status)
                return status, response.headers, response.read()
        except HTTPException as exc:
            raise RuntimeError(f"Invalid HTTP response for {path}") from exc
        finally:
            conn.close()

    def _json(self, *args, **kwargs):
        return json.loads(self._request(*args, **kwargs)[2])

    def probe_leave(self):
        """Check the auth endpoint before requesting administrator credentials."""
        self._request("/auth/", timeout=10, allowed=(401, 403, 405, 422))

    def login(self, username, password):
        self._cookie = ""
        _, headers, _ = self._request(
            "/auth/", "POST", {"username": username, "password": password}, form=True
        )
        cookies = SimpleCookie()
        for header in headers.get_all("Set-Cookie", []):
            cookies.load(header)
        if "id" not in cookies or not cookies["id"].value:
            raise RuntimeError("Missing MultiDirectory session cookie")
        self._cookie = cookies["id"].coded_value
        try:
            self._request("/auth/me")
        except Exception:
            self._cookie = ""
            raise

    def service_info(self, explicit_dns=None):
        version = None
        try:
            info = self._json("/openapi.json").get("info", {})
            if info.get("title") == "MultiDirectory":
                version = re.fullmatch(
                    r"v?(\d{1,8})\.(\d{1,8})\.(\d{1,8})(?:e-\d+|-f)?",
                    str(info.get("version")),
                )
        except (RuntimeError, OSError, ValueError, AttributeError):
            self.ctx.log("Unknown MultiDirectory API version")
        if version and tuple(map(int, version.groups())) < (3, 3, 1):
            return None
        try:
            data = self._json("/system/service_info")
        except ApiError as exc:
            if not version and exc.status == 404:
                return None
            raise
        if not isinstance(data, dict) or data.get("md_edition") not in (
            "Enterprise",
            "Community",
        ):
            raise ValueError("Invalid MultiDirectory service_info")
        domain = _domain(data.get("domain_ldap_name"))
        servers = explicit_dns or data.get("md_dns_servers")
        if (
            not isinstance(servers, list)
            or not servers
            or not all(isinstance(s, str) for s in servers)
        ):
            raise ValueError("Invalid DNS server list")
        servers = list(dict.fromkeys(str(IPv4Address(s)) for s in servers))
        if not explicit_dns:
            domain, servers = self._select_dns(domain, servers)
        return {
            "domain_ldap_name": domain,
            "md_edition": data["md_edition"].lower(),
            "md_dns_servers": servers,
        }

    def _probe(self, server, domain, deadline):
        for _ in range(3):
            truncated = False
            for tcp in (False, True):
                start = time.monotonic()
                remaining = min(2, deadline - start)
                if remaining <= 0:
                    return None
                args = [
                    "timeout",
                    f"{remaining:.3f}s",
                    "dig",
                    "-r",
                    "@" + server,
                    domain + ".",
                    "IN",
                    "SOA",
                    "+time=2",
                    "+tries=1",
                    "+nosearch",
                    "+nomultiline",
                    "+class",
                    "+ttlid",
                    "+noall",
                    "+comments",
                    "+answer",
                    "+authority",
                    "+stats",
                ]
                res = self.ctx.run(
                    args + (["+tcp"] if tcp else ["+notcp", "+ignore"]), check=False
                )
                output = res.stdout
                status = re.search(r"status: (\w+),", output)
                tc = re.search(r"^;; flags:[^;]*\btc\b", output, re.MULTILINE)
                self.ctx.log(
                    f"SOA {domain} {server} tcp={tcp} rc={res.returncode} "
                    f"status={status[1] if status else '-'}"
                )
                if res.returncode in (9, 124) or (status and status[1] == "SERVFAIL"):
                    continue
                if tc:
                    truncated = not tcp
                    continue
                if res.returncode or not status or status[1] != "NOERROR":
                    return None
                answer = output.partition(";; ANSWER SECTION:")[2].split(";;")[0]
                if not re.search(
                    r"^" + re.escape(domain) + r"\.\s+\d+\s+IN\s+SOA\s",
                    answer,
                    re.IGNORECASE | re.MULTILINE,
                ):
                    return None
                if tcp and not truncated:
                    break
                latency = re.search(r"Query time: (\d+)", output)
                return (
                    int(latency[1])
                    if latency
                    else int(1000 * (time.monotonic() - start))
                )
        return None

    def _select_dns(self, domain, servers):
        from concurrent.futures import ThreadPoolExecutor

        from .dns import DNS

        dns = DNS(self.ctx)
        for zone in (domain, domain.partition(".")[2]):
            if "." not in zone:
                break
            deadline = time.monotonic() + 30
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = pool.map(
                    lambda ip, zone=zone, deadline=deadline: self._probe(
                        ip, zone, deadline
                    ),
                    servers,
                )
                ranked = sorted(
                    (ms, ip) for ms, ip in zip(results, servers) if ms is not None
                )
            if ranked:
                selected = [ip for _, ip in ranked[:3] if dns.check_srv(zone, ip)]
                if selected:
                    return zone, selected
                break
        raise RuntimeError("DNS zone or LDAP/Kerberos SRV records unavailable")

    def search(self, base, scope, query, attributes, limit=10):
        return self._json(
            "/entry/search",
            "POST",
            {
                "base_object": base,
                "scope": scope,
                "deref_aliases": 0,
                "size_limit": limit,
                "time_limit": 0,
                "types_only": False,
                "filter": query,
                "attributes": attributes,
            },
        )

    def domain(self):
        data = self.search(
            "",
            0,
            "(objectClass=*)",
            [
                "dnsHostName",
                "rootDomainNamingContext",
                "defaultNamingContext",
                "namingContexts",
                "subschemaSubentry",
                "supportedLDAPVersion",
                "supportedSASLMechanisms",
                "supportedExtension",
                "supportedControl",
                "supportedFeatures",
                "vendorName",
                "name",
                "vendorVersion",
                "objectClass",
            ],
            0,
        )
        self._root_host = _attribute(data, "dnsHostName")
        for attr in (
            "defaultNamingContext",
            "rootDomainNamingContext",
            "namingContexts",
        ):
            value = _attribute(data, attr)
            if value:
                parts = [
                    s.strip()[3:]
                    for s in value.lower().split(",")
                    if s.strip().startswith("dc=")
                ]
                if parts:
                    return _domain(".".join(parts))
        return _domain(
            _attribute(data, "dnsDomainName") or _attribute(data, "dnsForestName")
        )

    def controller(self, ip, domain, saved=None):
        domain = _domain(domain)
        try:
            name = self._controller_from_zone(ip, domain)
        except (RuntimeError, OSError, ValueError, TypeError, AttributeError):
            self.ctx.log("Controller lookup via DNS API unavailable")
            name = None
        fallback = None
        for candidate in (name, self._root_host, self.host):
            try:
                host = _domain((candidate or "").rstrip("."))
            except ValueError:
                continue
            if host.endswith("." + domain):
                return host
            if host == domain and candidate in (name, self._root_host):
                fallback = domain
        try:
            ptr = socket.gethostbyaddr(ip)[0]
        except OSError:
            ptr = ""
        for candidate in (ptr, saved):
            try:
                host = _domain((candidate or "").rstrip("."))
            except ValueError:
                continue
            if host == domain or host.endswith("." + domain):
                return host
        return fallback

    def _controller_from_zone(self, ip, domain):
        names = set()
        zones = self._json("/dns/zone")
        for zone in zones.values() if isinstance(zones, dict) else zones:
            for rr in zone.get("rrsets") or []:
                name = rr.get("name", "").lower().rstrip(".")
                if rr.get("type", "").upper() != "A" or not (
                    name == domain or name.endswith("." + domain)
                ):
                    continue
                for record in rr.get("records") or []:
                    if (
                        not record.get("disabled")
                        and record.get("content", "").split(" ")[0] == ip
                    ):
                        names.add(_domain(name))
        return min(names, key=lambda n: (n == domain, n), default=None)

    def _computer(self, hostname, domain, dn=None):
        if not re.fullmatch(r"[a-zA-Z0-9-]+", hostname):
            raise ValueError("Invalid computer name")
        base = ",".join("dc=" + part for part in _domain(domain).split("."))
        query = "(objectClass=computer)"
        if not dn:
            query = (
                f"(&{query}(|(cn={hostname})(sAMAccountName={hostname})"
                f"(sAMAccountName={hostname}$)(servicePrincipalName=host/{hostname}.{domain})))"
            )
        data = self.search(
            dn or base, 0 if dn else 2, query, ["cn", "userAccountControl"]
        )
        rows = data.get("search_result")
        if not isinstance(rows, list) or any(
            not row.get("object_name") for row in rows
        ):
            raise ValueError("Invalid LDAP search result")
        if len(rows) > 1:
            raise RuntimeError("Duplicate computer accounts")
        return base, rows[0] if rows else None

    def _uac(self, dn, value):
        mod = {"type": "userAccountControl", "vals": [str(value)]}
        self._request(
            "/entry/update_many",
            "PATCH",
            [{"object": dn, "changes": [{"operation": 2, "modification": mod}]}],
        )

    def set_enabled(self, hostname, domain, enabled=False, dn=None):
        _, row = self._computer(hostname, domain, dn)
        if not row:
            return None
        current = _attribute(row, "userAccountControl")
        if current.isdecimal():
            value = int(current)
            updated = ((value & ~2) or 4096) if enabled else (value | 2)
            if updated != value:
                self._uac(row["object_name"], updated)
        else:
            self.ctx.log("Missing userAccountControl; update skipped")
        return row["object_name"]

    def ensure_computer(self, hostname, domain):
        dn = self.set_enabled(hostname, domain, True)
        if dn:
            return dn
        base = ",".join("dc=" + part for part in _domain(domain).split("."))
        dn = f"cn={hostname},cn=computers,{base}"
        self._request(
            "/entry/add",
            "POST",
            {
                "entry": dn,
                "attributes": [
                    {"type": "objectClass", "vals": ["top", "computer"]},
                    {"type": "description", "vals": [""]},
                ],
            },
        )
        self._uac(dn, 4096)
        return dn

    def keytab(self, principals, edition, realm):
        names = list(principals)
        if edition.lower() == "community":
            for name in names:
                primary, instance = name.split("/", 1)
                try:
                    self._request(
                        "/kerberos/principal/add",
                        "POST",
                        {"primary": primary, "instance": instance},
                    )
                except ApiError as exc:
                    self.ctx.log(str(exc))
            payload = [f"{name}@{realm}" for name in names]
        elif edition.lower() == "enterprise":
            payload = {"names": names, "is_rand_key": True}
        else:
            raise ValueError("Unknown edition")
        _, headers, data = self._request(
            "/kerberos/ktadd", "POST", payload, binary=True
        )
        if data[:2] not in (b"\x05\x01", b"\x05\x02") or re.search(
            "json|text|html", headers.get("Content-Type", ""), re.IGNORECASE
        ):
            raise ValueError("Invalid binary keytab")
        return data

    def guid(self, dn):
        data = self.search(dn, 0, "(objectClass=computer)", ["objectGUID"], 1)
        return str(UUID(_attribute(data, "objectGUID")))

    def salt_key(self):
        value = self._request("/salt/master/key")[2].decode().strip().strip('"')
        if not re.fullmatch(r"[a-fA-F0-9:]+", value):
            raise ValueError("Invalid Salt master fingerprint")
        return value

    def salt_delete(self, guid):
        self._request("/salt/minion/" + str(UUID(guid)), "DELETE", allowed=(404,))

    def salt_accept(self, guid, connected=None):
        guid = str(UUID(guid))
        deadline = time.monotonic() + 40
        for attempt in range(40):
            if time.monotonic() >= deadline:
                break
            if attempt:
                time.sleep(1)
            try:
                status, _, body = self._request(
                    "/salt/minion", "POST", {"id": guid}, timeout=10, allowed=(400,)
                )
            except socket.timeout:
                self.ctx.log("Salt API timeout")
                if connected and connected():
                    return
                continue
            except ApiError as exc:
                if exc.status < 500 and exc.status != 429:
                    raise
                continue
            if status == 200 or b"minion already exists" in body.lower():
                if connected is None or connected():
                    return
                raise RuntimeError(
                    "Salt connection not confirmed. Check accepted, pending and denied "
                    "keys for " + guid + " on the master before retrying."
                )
        raise RuntimeError("Salt enrollment timed out for " + guid)
