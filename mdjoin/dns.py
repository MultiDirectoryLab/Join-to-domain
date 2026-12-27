"""Computer identity and persistent DNS settings for Linux hosts."""

import ipaddress
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from .state import DOMAIN

MANAGED = "# Managed by MULTIDIRECTORY DNS"
NM_KEYS = (
    "ipv4.dns",
    "ipv4.ignore-auto-dns",
    "ipv4.dns-priority",
    "ipv6.ignore-auto-dns",
)


def valid_hostname(name):
    return bool(
        1 <= len(name) <= 15
        and re.search("[a-z]", name)
        and re.fullmatch("[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", name)
    )


def normalize_servers(servers):
    raw = servers if isinstance(servers, str) else " ".join(servers)
    parts = raw.replace(",", " ").split()
    if not 1 <= len(parts) <= 3 or not all(item.strip() for item in raw.split(",")):
        raise ValueError("Укажите от одного до трёх IPv4-адресов DNS")
    return [str(ipaddress.IPv4Address(item)) for item in parts]


def resolver_text(old, servers, replace):
    lines = ["nameserver " + ip for ip in servers]
    for line in old.splitlines():
        match = re.match(r"\s*nameserver\s+(\S+)", line)
        if not match or (not replace and match[1] not in servers):
            lines.append(line)
    return "\n".join(lines) + "\n"


def _read(path):
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _publish(path, text, mode, preserve=False):
    if path.is_symlink():
        raise RuntimeError(f"Недопустимая символическая ссылка {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        temp.write_text(text, encoding="utf-8")
        if preserve and path.exists():
            stat = path.stat()
            os.chown(temp, stat.st_uid, stat.st_gid)
            shutil.copystat(path, temp)
        else:
            temp.chmod(mode)
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


class DNS:
    def __init__(self, ctx):
        self.ctx = ctx
        self.root = ctx.root
        self.resolver = self.root / "etc/resolv.conf"

    def _query(self, *args, optional=False):
        try:
            result = self.ctx.run(
                list(args), check=not optional, env=dict(os.environ, LC_ALL="C")
            )
        except FileNotFoundError:
            if optional:
                return ""
            raise
        return (result.stdout or "").strip() if not result.returncode else ""

    def _write(self, path, text, mode=0o644, preserve=False, managed=False):
        if path.is_symlink() or (
            managed and path.exists() and MANAGED not in _read(path).splitlines()
        ):
            raise RuntimeError(f"Отказ от замены чужой конфигурации {path}")
        self.ctx.backup(path)
        _publish(path, text, mode, preserve)

    @property
    def _snapshot(self):
        return self.ctx.backup_dir / "dns-runtime.json"

    def _remember(self, key, value):
        data = json.loads(_read(self._snapshot) or "{}")
        if key not in data:
            data[key] = value
            _publish(self._snapshot, json.dumps(data), 0o600)
        return data[key]

    def _save_hostname(self):
        host = self._query("hostname")
        nm = ""
        if (
            self._query("nmcli", "-t", "-f", "RUNNING", "general", optional=True)
            == "running"
        ):
            nm = self._query("nmcli", "general", "hostname")
        self._remember("hostname", [host, nm])

    def hostname(self, name=None, domain=""):
        short = (name if name is not None else self._query("hostname", "-s")).lower()
        if not valid_hostname(short):
            raise ValueError(f"Некорректное имя компьютера {short}")
        if not domain:
            return short
        if not DOMAIN.fullmatch(domain) or len(domain) > 253:
            raise ValueError("Некорректное доменное имя")
        fqdn = f"{short}.{domain}"
        self.ctx.log(f"hostname: {fqdn}")
        if self.ctx.dry_run:
            return short
        self._save_hostname()
        path = self.root / "etc/hostname"
        if shutil.which("hostnamectl"):
            self.ctx.backup(path)
            self.ctx.run(["hostnamectl", "set-hostname", fqdn])
        else:
            self._write(path, fqdn + "\n")
            self.ctx.run(["hostname", fqdn])
        hosts = self.root / "etc/hosts"
        if hosts.exists():
            line = f"127.0.1.1\t{fqdn} {short}"
            text, count = re.subn(
                r"(?m)^[ \t]*127\.0\.1\.1[ \t]+.*$", line, _read(hosts)
            )
            if not count:
                text = text.rstrip("\n") + "\n" + line + "\n"
            self._write(hosts, text, preserve=True)
        return short

    def prompt_hostname(self, domain, default=""):
        current = default or self._query("hostname", "-s").lower()
        while True:
            name = input(f"Имя компьютера [{current}] ").strip().lower() or current
            if valid_hostname(name):
                return self.hostname(name, domain)
            print(
                "Введите 1–15 латинских букв, цифр или дефисов, включая хотя бы одну букву."
            )

    def check_srv(self, domain, server=None):
        if not DOMAIN.fullmatch(domain.rstrip(".")) or len(domain.rstrip(".")) > 253:
            return False
        resolver = ["@" + str(ipaddress.IPv4Address(server))] if server else []
        valid = True
        for service in ("_ldap", "_kerberos"):
            name = f"{service}._tcp.{domain.lower().rstrip('.')}."
            text = self._query(
                "dig",
                "-r",
                *resolver,
                name,
                "IN",
                "SRV",
                "+time=2",
                "+tries=1",
                "+nosearch",
                "+noall",
                "+answer",
                optional=True,
            )
            found = any(
                len(row) >= 8
                and row[0].lower() == name
                and row[2:4] == ["IN", "SRV"]
                and row[6].isdigit()
                and 0 < int(row[6]) <= 65535
                and row[7] != "."
                for row in map(str.split, text.splitlines())
            )
            self.ctx.log(f"DNS SRV {name} via {server or 'system'}: {found}")
            valid &= found
        return valid

    def prompt(self, servers=(), domain="", mode=""):
        if not mode and domain and self.check_srv(domain):
            return []
        env = os.getenv("MD_DNS_SERVER", "")
        if env.lower() in ("0", "no", "none", "skip"):
            return []
        if env:
            return self.configure(env, domain, mode)
        default = ",".join(normalize_servers(servers)) if servers else ""
        if mode != "bootstrap":
            while True:
                choice = input("Настроить DNS? 1. Да  2. Нет [1] ").strip() or "1"
                if choice == "2":
                    return []
                if choice == "1":
                    break
        while True:
            raw = (
                input(f"IPv4-адреса DNS через запятую [{default}] ").strip() or default
            )
            try:
                return self.configure(raw, domain, mode or "explicit")
            except ValueError as exc:
                print(exc)

    def configure(self, servers, domain="", mode=""):
        servers = normalize_servers(servers)
        if self.ctx.dry_run:
            self.ctx.log(f"DNS: {servers}")
            return servers
        if domain:
            if not mode and self.check_srv(domain):
                return []
            for server in servers:
                if not self.check_srv(domain, server):
                    raise ValueError(f"DNS {server} не возвращает SRV для {domain}")
        self._apply(servers, bool(mode))
        self._query("resolvectl", "flush-caches", optional=True)
        if not domain or self.check_srv(domain):
            return servers
        if self._resolved():
            self.ctx.run(["systemctl", "restart", "systemd-resolved.service"])
        for _ in range(3):
            time.sleep(1)
            if self.check_srv(domain):
                return servers
        raise RuntimeError(f"Системный DNS не возвращает SRV для {domain}")

    def _resolved(self):
        return self.resolver.resolve() in {
            self.root / "run/systemd/resolve" / name
            for name in ("resolv.conf", "stub-resolv.conf")
        }

    def _apply(self, servers, replace):
        route = self._query("ip", "-4", "route", "get", servers[0], optional=True)
        match = re.search(r"\bdev\s+(\S+)", route)
        if not match:
            route = self._query("ip", "route", "show", "default", optional=True)
            match = re.search(r"\bdev\s+(\S+)", route)
        iface = match[1] if match else ""
        if iface and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]*", iface):
            raise RuntimeError("Некорректное имя интерфейса")
        if iface:
            mapping = self._query(
                "netplan", "generate", "--mapping", iface, optional=True
            )
            match = re.match(r"id=([^,]+),\s+backend=", mapping)
            if match:
                return self._netplan(servers, match[1])
            active = self._query(
                "nmcli",
                "-t",
                "-f",
                "UUID,DEVICE",
                "connection",
                "show",
                "--active",
                optional=True,
            )
            for line in active.splitlines():
                uuid, _, device = line.partition(":")
                if device == iface and uuid:
                    return self._nm(servers, replace, iface, uuid)
            status = self._query(
                "networkctl", "--no-pager", "status", iface, optional=True
            )
            match = re.search(r"Network File:\s+(/\S+)", status)
            if match:
                return self._networkd(servers, replace, iface, Path(match[1]).name)
        release = _read(self.root / "etc/os-release")
        if (self.root / "etc/net/ifaces").is_dir() and re.search(
            r"(?m)^ID(?:_LIKE)?=.*\b(?:altlinux|alt|sisyphus)\b", release
        ):
            return self._alt(servers, replace, iface)
        if self._resolved():
            existing = self._query("resolvectl", "dns")
            match = re.search(r"(?m)^Global:[ \t]*(.*)$", existing)
            ns = self._merge(servers, match[1] if match else "", replace)
            self._remember("resolved", True)
            self._write(
                self.root / "etc/systemd/resolved.conf.d/MultiDirectory.conf",
                f"[Resolve]\nDNS=\nDNS={ns}\n",
            )
            self.ctx.run(["systemctl", "restart", "systemd-resolved.service"])
            return
        if self.resolver.is_symlink():
            raise RuntimeError("Неизвестный владелец /etc/resolv.conf")
        old = _read(self.resolver)
        for line in old.splitlines():
            if not re.search(
                "generated by|managed by|do not edit", line, re.IGNORECASE
            ):
                continue
            if (
                line.lower() != "# generated by networkmanager"
                or not self.ctx.run(
                    ["systemctl", "is-active", "--quiet", "NetworkManager.service"],
                    check=False,
                ).returncode
            ):
                raise RuntimeError("Не удалось определить владельца /etc/resolv.conf")
        self._write(self.resolver, resolver_text(old, servers, replace))

    @staticmethod
    def _merge(servers, existing, replace):
        extra = [] if replace else existing.replace(",", " ").split()
        return " ".join(dict.fromkeys(servers + extra))

    def _nm(self, servers, replace, iface, uuid):
        old = {
            key: self._query("nmcli", "-g", key, "connection", "show", "uuid", uuid)
            for key in NM_KEYS
        }
        if self._remember("nm", [uuid, old])[0] != uuid:
            raise RuntimeError("Изменилось подключение NetworkManager")
        ns = self._merge(servers, old["ipv4.dns"], replace)
        self.ctx.run(["nmcli", "connection", "modify", "uuid", uuid, "ipv4.dns", ns])
        self.ctx.run(["nmcli", "device", "reapply", iface])

    def _networkd(self, servers, replace, iface, config):
        if config.startswith("10-netplan-") or not re.fullmatch(
            r"[\w.-]+\.network", config
        ):
            raise RuntimeError(f"Неизвестный профиль networkd {config}")
        existing = self._query("resolvectl", "dns", iface).partition(":")[2]
        ns = self._merge(servers, existing, replace)
        path = self.root / f"etc/systemd/network/{config}.d/00-multidirectory-dns.conf"
        self._remember("networkd", iface)
        self._write(path, f"{MANAGED}\n[Network]\nDNS=\nDNS={ns}\n", managed=True)
        self.ctx.run(["networkctl", "reload"])
        self.ctx.run(["networkctl", "reconfigure", iface])

    def _netplan(self, servers, identifier):
        if not re.fullmatch("[A-Za-z0-9_-]+", identifier):
            raise RuntimeError("Некорректный идентификатор Netplan")
        for kind in [
            "ethernets",
            "wifis",
            "bonds",
            "bridges",
            "vlans",
            "tunnels",
            "vrfs",
            "dummy-devices",
        ]:
            key = f"{kind}.{identifier}"
            if self._query("netplan", "get", key, optional=True) not in ("", "null"):
                break
        else:
            raise RuntimeError(f"Неизвестное подключение Netplan {identifier}")
        path = self.root / "etc/netplan/00-multidirectory-dns.yaml"
        self._remember("netplan", True)
        self._write(
            path,
            f'{MANAGED}\nnetwork:\n  version: 2\n  {kind}:\n    "{identifier}":\n'
            f"      nameservers:\n        addresses: [{', '.join(servers)}]\n",
            mode=0o600,
            managed=True,
        )
        effective = self._query("netplan", "get", key + ".nameservers.addresses")
        values = [
            line.strip()[2:].strip("'\"")
            for line in effective.splitlines()
            if line.strip().startswith("- ")
        ]
        if values[: len(servers)] != servers:
            raise RuntimeError("Netplan не применил указанный порядок DNS")
        self.ctx.run(["netplan", "apply"])

    def _runtime_source(self, source):
        if source not in self._query("resolvconf", "-i").split():
            return None
        text = self._query("resolvconf", "-l", source)
        return "".join(
            line + "\n"
            for line in text.splitlines()
            if line and not line.startswith("# resolv.conf from ")
        )

    def _alt(self, servers, replace, iface):
        path = self.root / "etc/net/ifaces" / iface / "resolv.conf"
        if not iface or not path.parent.is_dir() or path.is_symlink():
            raise RuntimeError("Не удалось определить активный интерфейс etcnet")
        self._save_hostname()
        source = iface + ".multidirectory"
        old = self._runtime_source(source)
        self._remember("source:" + source, old)
        text = resolver_text(_read(path), servers, replace)
        self._write(path, text, preserve=True)
        expected = "".join(line + "\n" for line in text.splitlines() if line)
        if old != expected:
            self.ctx.run(["resolvconf", "-x", "-a", source], input=text)
        if self._runtime_source(source) != expected:
            raise RuntimeError(f"Не удалось обновить DNS для {iface}")
        if not re.search(
            r"""(?im)^\s*(DISABLED|NM_CONTROLLED)=["']?yes""",
            _read(path.parent / "options"),
        ):
            return
        binary = shutil.which("resolvconf")
        if not binary or not os.path.isabs(binary):
            raise RuntimeError("Не найден resolvconf")
        unit = f"multidirectory-dns-{iface}.service"

        def state(verb):
            return self.ctx.run(["systemctl", verb, unit], check=False).stdout.strip()

        enabled = state("is-enabled") or "not-found"
        if enabled not in (
            "enabled",
            "enabled-runtime",
            "disabled",
            "not-found",
            "static",
            "indirect",
        ):
            raise RuntimeError(f"{unit}: {enabled}")
        self._remember("unit:" + unit, [enabled, state("is-active")])
        self._write(
            self.root / "etc/systemd/system" / unit,
            f"""[Unit]
Description=MultiDirectory DNS source for {iface}
Wants=network-online.target
After=NetworkManager.service network-online.target
Before=sssd.service

[Service]
Type=oneshot
RemainAfterExit=yes
StandardInput=file:{path}
ExecStart={binary} -x -a {source}
ExecStop={binary} -f -d {source}

[Install]
WantedBy=multi-user.target
""",
        )
        self.ctx.run(["systemctl", "daemon-reload"])
        self.ctx.run(["systemctl", "--quiet", "enable", unit])

    def before_restore(self):
        """Stop managed ALT DNS units while their files still describe them."""
        if self.ctx.dry_run or not self.ctx.backup_dir or not self._snapshot.exists():
            return {}
        data = json.loads(_read(self._snapshot))
        unit_dir = self.root / "etc/systemd/system"
        for key in data:
            if key.startswith("unit:"):
                unit = key[5:]
                if (
                    self._query("systemctl", "is-active", unit, optional=True)
                    == "active"
                ):
                    self.ctx.run(["systemctl", "stop", unit])
                unit_file = unit_dir / unit
                link = unit_dir / "multi-user.target.wants" / unit
                if not any(path.exists() or path.is_symlink() for path in (unit_file, link)):
                    # The prior attempt may have restored an absent unit file.
                    continue
                result = self.ctx.run(
                    ["systemctl", "--quiet", "disable", unit], check=False
                )
                if result.returncode:
                    if link.is_symlink() or data[key][0] != "not-found":
                        raise RuntimeError(f"Не удалось отключить {unit}")
        for key in data:
            if key.startswith("source:"):
                self.ctx.run(["resolvconf", "-f", "-d", key[7:]])
        return data

    def restore(self, data=None):
        """Restore runtime settings after the transaction restored the files."""
        if data is None:
            data = self.before_restore()
        for key, old in data.items():
            if key.startswith("source:"):
                source = key[7:]
                if old is not None:
                    self.ctx.run(["resolvconf", "-x", "-a", source], input=old)
                if self._runtime_source(source) != old:
                    raise RuntimeError(f"Не удалось восстановить {source}")
                self.ctx.run(["resolvconf", "-u"])
            elif key.startswith("unit:"):
                unit = key[5:]
                self.ctx.run(["systemctl", "daemon-reload"])
                if old[0] in ("enabled", "enabled-runtime"):
                    extra = ["--runtime"] if old[0] == "enabled-runtime" else []
                    self.ctx.run(["systemctl", "enable", *extra, unit])
                if old[1] == "active":
                    self.ctx.run(["systemctl", "start", unit])
        if "nm" in data:
            uuid, properties = data["nm"]
            options = [item for key in NM_KEYS for item in (key, properties[key])]
            self.ctx.run(["nmcli", "connection", "modify", "uuid", uuid, *options])
            self.ctx.run(["nmcli", "connection", "up", "uuid", uuid])
        if "networkd" in data:
            self.ctx.run(["networkctl", "reload"])
            self.ctx.run(["networkctl", "reconfigure", data["networkd"]])
        elif data.get("networkd_reload"):
            self.ctx.run(["networkctl", "reload"])
        if "netplan" in data:
            self.ctx.run(["netplan", "apply"])
        if "resolved" in data:
            self.ctx.run(["systemctl", "restart", "systemd-resolved.service"])
        if "hostname" in data:
            host, nm = data["hostname"]
            if nm:
                self.ctx.run(["nmcli", "general", "hostname", nm])
            self.ctx.run(["hostname", host])
            if self._query("hostname") != host:
                raise RuntimeError("Не удалось восстановить имя компьютера")
