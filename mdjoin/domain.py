"""Native lifecycle for new installations. Do not mix backup formats."""

import errno
import shutil
import socket
from datetime import datetime, timezone
from getpass import getpass

from . import config, pam, salt
from .api import ApiError, Client
from .dns import DNS, valid_hostname
from .packages import Packages, select_edition
from .state import parse, status
from .transaction import (
    disable_sockets,
    generations,
    track_sssd_cache,
    transaction,
    unwind,
)


def authenticate(client):
    client.ctx.phase("credentials.input")
    username = input("Логин администратора: ").strip()
    if not username:
        raise ValueError("Empty username")
    password = getpass("Пароль: ")
    client.ctx.phase("auth.login")
    client.login(username, password)


def serialize(fields):
    lines = []
    for key, value in fields.items():
        if any(c in value for c in '\n\r\x00`$"'):
            raise ValueError("Invalid state field " + key)
        lines.append(f'{key}="{value}"')
    return "\n".join(lines) + "\n"


def saved(ctx):
    state = ctx.root / "etc/MultiDirectory/state/join.env"
    if not generations(ctx) or status(ctx)["state"] != "recorded":
        raise RuntimeError("No complete native membership")
    return parse(state.read_text())


def switch_target(ctx, server):
    """Verify the new directory while the current membership is still active."""
    previous = saved(ctx)
    if not server:
        server = input("Новый контроллер MultiDirectory: ").strip()
    client = Client(ctx, server)
    client.install_certificate(probe=True)
    info = client.service_info([client.ip] if client.host == client.ip else None)
    authenticate(client)
    domain = client.domain()
    if domain == previous["DOMAIN"]:
        raise RuntimeError("Use Rejoin for the current domain")
    if info is not None and info["domain_ldap_name"] != domain:
        raise RuntimeError("RootDSE or service_info mismatch")
    edition = info["md_edition"] if info is not None else select_edition()
    servers = info["md_dns_servers"] if info is not None else [client.ip]
    if not any(DNS(ctx).check_srv(domain, address) for address in servers):
        raise RuntimeError("New domain DNS verification failed")
    if edition == "enterprise" and not all(shutil.which(x) for x in ("salt-minion", "salt-call")):
        raise RuntimeError("Install Salt first")
    controller = client.controller(client.ip, domain)
    if not controller:
        raise RuntimeError("Controller lookup failed")
    return client, domain, edition, servers, controller, DNS(ctx).hostname()


def is_alt_sssd_default(ctx, path, packages):
    """Recognize the inactive, unmodified SSSD configuration shipped by ALT."""
    if not packages.alt or not path.is_file() or path.is_symlink():
        return False
    state = ctx.run(["systemctl", "show", "sssd.service", "-p", "ActiveState", "--value"])
    if state.stdout.strip() != "inactive":
        return False
    owner = ctx.run(["rpm", "-qf", "--qf", "%{NAME}", str(path)], check=False)
    if owner.returncode or owner.stdout.strip() != "sssd":
        return False
    verification = ctx.run(["rpm", "-Vf", str(path)], check=False)
    if verification.returncode:
        return False
    from configparser import ConfigParser, Error

    parser = ConfigParser(interpolation=None)
    try:
        parser.read_string(path.read_text())
    except (Error, OSError, UnicodeError):
        return False
    return (parser.has_section("sssd")
            and not parser.get("sssd", "domains", fallback="").strip()
            and all("/" not in section for section in parser.sections()))


def connect(ctx, action, server):
    state = ctx.root / "etc/MultiDirectory/state/join.env"
    previous = saved(ctx) if action == "rejoin" and generations(ctx) else {}
    switch = None
    if action == "join" and generations(ctx):
        config.preflight(ctx)
        missing = Packages(ctx).missing()
        if missing:
            raise RuntimeError("Missing: " + ", ".join(missing))
        switch = switch_target(ctx, server)
        ctx.log("Restoring local settings before joining " + switch[1])
        unwind(ctx)
    if not previous:
        if generations(ctx) or status(ctx)["state"] != "no_record":
            raise RuntimeError("Existing domain state. Use its original backend.")
        for path in (
            "etc/krb5.keytab",
            "etc/MultiDirectory/state/original-backup",
        ):
            if (ctx.root / path).exists():
                raise RuntimeError("Existing configuration: " + path)
    packages = Packages(ctx)
    sssd = ctx.root / "etc/sssd/sssd.conf"
    if not previous and (sssd.exists() or sssd.is_symlink()):
        if not is_alt_sssd_default(ctx, sssd, packages):
            raise RuntimeError("Existing configuration: etc/sssd/sssd.conf")
    config.preflight(ctx)
    missing = packages.missing()
    if missing:
        raise RuntimeError("Missing: " + ", ".join(missing))
    if switch:
        client = switch[0]
    else:
        ctx.phase("server.input")
        host = server or previous.get("API_HOST") or input("MultiDirectory: ").strip()
        ctx.phase("server.resolve")
        client = Client(ctx, host)
    dns = DNS(ctx)
    ctx.phase("transaction.snapshot")
    with transaction(ctx):
        if switch:
            client.install_certificate(expected=client.certificate)
            _, verified_domain, verified_edition, verified_servers, _, _ = switch
            info = {"domain_ldap_name": verified_domain, "md_edition": verified_edition,
                    "md_dns_servers": verified_servers}
        else:
            ctx.phase("tls")
            client.install_certificate()
            ctx.phase("service.info")
            info = client.service_info([client.ip] if client.host == client.ip else None)
        if info is None:
            edition = previous.get("EDITION") or select_edition()
            servers = dns.prompt([client.ip], "")
            authenticate(client)
            domain = client.domain()
            info = {"md_dns_servers": [client.ip]}
        else:
            domain = info["domain_ldap_name"]
            edition = info["md_edition"]
        enterprise = edition == "enterprise"
        if previous and (
            domain != previous["DOMAIN"] or edition != previous["EDITION"]
        ):
            raise RuntimeError("Domain or edition differs from saved membership")
        if enterprise and not all(
            shutil.which(x) for x in ("salt-minion", "salt-call")
        ):
            raise RuntimeError("Install Salt first")
        if "domain_ldap_name" in info:
            ctx.phase("dns.setup")
            servers = dns.prompt(info["md_dns_servers"], domain)
            if not switch:
                authenticate(client)
        ctx.phase("domain.srv")
        if client.domain() != domain or not dns.check_srv(domain):
            raise RuntimeError("RootDSE or DNS mismatch")
        ctx.phase("controller.lookup")
        controller = switch[4] if switch else client.controller(
            client.ip, domain, previous.get("CONTROLLER_FQDN")
        )
        if not controller:
            raise RuntimeError("Controller lookup failed")
        ctx.phase("hostname")
        name = dns.hostname(switch[5], domain) if switch else (previous.get("HOSTNAME") or dns.prompt_hostname(domain))
        if not valid_hostname(name):
            raise ValueError("Invalid hostname")
        fqdn = name + "." + domain
        base = ",".join("dc=" + part for part in domain.split("."))
        ctx.log("Checking computer account and requesting keytab")
        ctx.phase("computer.account")
        dn = client.ensure_computer(name, domain)
        ctx.phase("keytab.request")
        keytab = client.keytab(
            ["host/" + name, "host/" + fqdn], edition, domain.upper()
        )
        ctx.phase("cache.snapshot")
        (ctx.backup_dir / "configured").touch()
        if not previous:
            track_sssd_cache(ctx, domain)
        ctx.phase("kerberos.config")
        config.configure(ctx, name, domain, servers or info["md_dns_servers"], keytab)
        ctx.log("Kerberos and LDAP checks passed")
        ctx.phase("sssd.sockets")
        disable_sockets(ctx)
        ctx.phase("pam.nss")
        pam.configure(ctx)
        if enterprise:
            (ctx.backup_dir / "salt").touch()
        guid = salt.configure(ctx, client, name, domain, dn) if enterprise else ""
        ctx.phase("sssd.start")
        ctx.log("Starting SSSD")
        ctx.run(["systemctl", "daemon-reload"])
        ctx.run(["systemctl", "enable", "sssd.service"])
        ctx.run(["systemctl", "restart", "sssd.service"])
        ctx.run(["systemctl", "is-active", "--quiet", "sssd.service"])
        ctx.phase("ssh")
        if shutil.which("sshd"):
            ctx.run(["sshd", "-t"])
            for unit in ("sshd.service", "ssh.service"):
                if not ctx.run(
                    ["systemctl", "is-active", "--quiet", unit], check=False
                ).returncode:
                    ctx.run(["systemctl", "reload-or-restart", unit])
                    break
        ctx.phase("state.save")
        fields = {
            "DOMAIN": domain,
            "REALM": domain.upper(),
            "LDAP_BASE_DN": base,
            "HOSTNAME": name,
            "FQDN": fqdn,
            "API_HOST": client.host,
            "CONTROLLER_FQDN": controller,
            "DNS_SERVERS": " ".join(servers or info["md_dns_servers"]),
            "EDITION": edition,
            "WITH_SALT": str(int(enterprise)),
            "LDAP_COMPUTER_OU": "cn=computers," + base,
            "COMPUTER_DN": dn,
            "SALT_MASTER": client.ip if enterprise else "",
            "SALT_MINION_ID": guid,
            "BACKUP_DIR": previous.get("BACKUP_DIR", str(ctx.backup_dir)),
            "JOINED_AT": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        ctx.write(state, serialize(fields))
    ctx.phase("finish")
    ctx.log("Joined " + domain)


def confirm_local_leave():
    if input("Только локальный выход без изменения сервера. Введите LEAVE: ") != "LEAVE":
        raise RuntimeError("Cancelled")


def leave_remote(ctx, fields):
    """Disable the computer and remove its key when the controller is reachable."""
    try:
        client = Client(ctx, fields.get("API_HOST") or fields["DOMAIN"])
        client.install_certificate(probe=True)
        client.probe_leave()
    except (ConnectionError, TimeoutError, socket.gaierror, ApiError) as error:
        ctx.log(f"Контроллер недоступен для выхода из домена: {error}")
        return False
    except OSError as error:
        if error.errno not in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
            raise
        ctx.log(f"Сеть контроллера недоступна: {error}")
        return False

    authenticate(client)
    if client.domain() != fields["DOMAIN"]:
        raise RuntimeError("Domain mismatch")
    minion = fields.get("SALT_MINION_ID")
    unit = "salt-minion.service"
    was_active = minion and not ctx.run(
        ["systemctl", "is-active", "--quiet", unit], check=False
    ).returncode
    try:
        if minion:
            ctx.run(["systemctl", "stop", unit])
            client.salt_delete(minion)
        client.set_enabled(
            fields["HOSTNAME"], fields["DOMAIN"], False, fields.get("COMPUTER_DN")
        )
    except BaseException:
        if was_active:
            result = ctx.run(["systemctl", "start", unit], check=False)
            if result.returncode:
                ctx.log("Salt could not be restarted after Leave failed")
        raise
    return True


def leave(ctx, offline=False):
    fields = saved(ctx)
    if offline or not leave_remote(ctx, fields):
        confirm_local_leave()
    unwind(ctx)


def renew(ctx):
    fields = saved(ctx)
    with transaction(ctx):
        Client(ctx, fields["API_HOST"]).install_certificate()
