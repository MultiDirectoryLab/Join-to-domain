"""Conservative local recovery when no original domain snapshot can be used."""

import re
import shutil
from pathlib import Path

from .dns import DNS, MANAGED, valid_hostname
from .salt import GPUPDATE, GUID, UNIT
from .state import DOMAIN, parse
from .transaction import folder, generations, transaction


# Files whose names or contents distinguish them from generic system settings.
METADATA = (
    "join.env",
    "manifest",
    "original-backup",
    "active-backup",
    "transaction.env",
    "rollback-in-progress",
)
ASSETS = {
    "etc/ssh/sshd_config.d/ssh_md.conf": "ssh_md.conf",
    "etc/sudoers.d/domain-admins": "sudoers.d/domain-admins",
    "etc/profile.d/multidirectory-prompt.sh": "profile.d/multidirectory-prompt.sh",
    "etc/systemd/resolved.conf.d/MultiDirectory.conf": "resolved.conf.d/MultiDirectory.conf",
    "etc/salt/minion.append": "salt/minion.append",
    "usr/local/sbin/md-cache-accountsservice-user": "accountsservice/md-cache-accountsservice-user",
    "usr/local/libexec/multidirectory/md-gpupdate": "md-gpupdate",
    "var/cache/salt/minion/extmods/modules/pkg.py": "_modules/pkg.py",
}
PAM_LOCAL = {
    "common-auth": r"pam_unix\.so",
    "common-account": r"pam_(?:unix|localuser|permit)\.so",
    "common-session": r"pam_(?:unix|systemd|permit)\.so",
    "common-password": r"pam_unix\.so",
    "system-auth": r"pam_unix\.so",
}


def _present(path):
    return path.exists() or path.is_symlink()


def _text(path):
    if not path.is_file() or path.is_symlink():
        return ""
    return path.read_text(errors="replace")


def _match(text, template):
    """Match rendered templates and require each repeated value to be identical."""
    fields = set()
    parts = []
    for index, part in enumerate(re.split(r"(__[A-Z_]+__)", template.strip())):
        if index % 2 == 0:
            parts.append(re.escape(part))
        else:
            field = part[2:-2]
            parts.append(
                f"(?P={field})" if field in fields else f"(?P<{field}>[^\n]+)"
            )
            fields.add(field)
    return re.fullmatch("".join(parts), text.strip()) if text and template else None


def _safe_parent(ctx, path):
    return path.parent.resolve() == ctx.root.resolve() / path.parent.relative_to(
        ctx.root
    )


def _active(ctx, unit):
    return ctx.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0


def _pam_allows_local_accounts(ctx):
    for filename, pattern in PAM_LOCAL.items():
        path = ctx.root / "etc/pam.d" / filename
        if _present(path):
            lines = path.read_text(errors="replace").splitlines()
            if not any(
                re.search(pattern + r"(?:\s|$)", line.split("#", 1)[0])
                for line in lines
            ):
                raise RuntimeError(f"Local PAM safety cannot be established: {path}")
    if re.search(r"(?m)^\s*(mac|audit|mic):\s*sssd\s*$", _text(ctx.root / "etc/parsec/mswitch.conf")):
        raise RuntimeError("Cannot stop SSSD safely while PARSEC references it")


def _keytab_owned(ctx, keytab, domain, hosts):
    if not keytab.is_file() or keytab.is_symlink() or not domain or not hosts:
        return False
    result = ctx.run(["klist", "-k", str(keytab)], check=False, timeout=30)
    if result.returncode:
        return False
    allowed = {
        f"host/{host}@{domain}" for host in hosts
    } | {f"host/{host}.{domain}@{domain}" for host in hosts}
    entries = [
        match.group(1).lower()
        for line in result.stdout.splitlines()
        for match in [re.match(r"^\s*\d+\s+(\S+)\s*$", line)]
        if match
    ]
    return bool(entries) and all(entry in allowed for entry in entries)


def _paths(ctx):
    root, assets = ctx.root, ctx.assets
    state = root / "etc/MultiDirectory/state"
    markers = {state / name for name in METADATA if _present(state / name)}
    for path in markers:
        if not path.is_file() or path.is_symlink() or not _safe_parent(ctx, path):
            raise RuntimeError(f"Unsafe recovery metadata: {path}")
    saved = {}
    try:
        saved = parse(_text(state / "join.env"))
    except ValueError:
        pass

    owned = set()
    for destination, source in ASSETS.items():
        path = root / destination
        if _match(_text(path), _text(assets / source)):
            owned.add(path)
    dns_file = root / "etc/systemd/resolved.conf.d/MultiDirectory.conf"
    if re.fullmatch(r"\[Resolve\]\nDNS=\nDNS=[0-9. ]+\n?", _text(dns_file)):
        owned.add(dns_file)
    netplan = root / "etc/netplan/00-multidirectory-dns.yaml"
    if _text(netplan).startswith(MANAGED + "\n"):
        owned.add(netplan)
    networkd = root / "etc/systemd/network"
    for path in networkd.glob("*.network.d/00-multidirectory-dns.conf"):
        if _text(path).startswith(MANAGED + "\n"):
            owned.add(path)
    sssd = root / "etc/sssd/sssd.conf"
    sssd_text = _text(sssd)
    managed_sssd = next(
        (
            match
            for name in ("default-sssd.conf", "astra-se-parsec-sssd.conf")
            for match in [_match(sssd_text, _text(assets / "sssd.conf.d" / name))]
            if match
        ),
        None,
    )
    krb = root / "etc/krb5.conf"
    managed_krb = _match(_text(krb), _text(assets / "krb5.conf"))
    domain = (
        managed_sssd["DOMAIN"] if managed_sssd else
        managed_krb["DOMAIN"] if managed_krb and markers else
        saved.get("DOMAIN", "")
    ).lower()
    if not DOMAIN.fullmatch(domain):
        domain = ""
    if not markers and not owned and not managed_sssd:
        return set()

    if managed_sssd:
        if not domain or (saved.get("DOMAIN") and saved["DOMAIN"].lower() != domain):
            raise RuntimeError("Conflicting MultiDirectory domains in local configuration")
        snippets = sssd.parent / "conf.d"
        if snippets.is_symlink() or (snippets.is_dir() and any(snippets.iterdir())):
            raise RuntimeError("SSSD snippets prevent conservative cleanup")
        _pam_allows_local_accounts(ctx)
        owned.add(sssd)
    elif _present(sssd) and (
        sssd.is_symlink()
        or re.search(r"(?mi)^\s*(\[domain/|domains\s*=\s*\S)", sssd_text)
    ):
        raise RuntimeError("SSSD configuration cannot be attributed to MultiDirectory")
    if managed_krb and domain and managed_krb["DOMAIN"].lower() == domain \
            and managed_krb["REALM"].lower() == domain:
        owned.add(krb)

    keytab = root / "etc/krb5.keytab"
    if _present(keytab):
        hosts = {
            value.lower().split(".")[0]
            for value in (saved.get("HOSTNAME", ""), _text(root / "etc/hostname").strip())
            if valid_hostname(value.lower().split(".")[0])
        }
        if krb not in owned or not _keytab_owned(ctx, keytab, domain, hosts):
            raise RuntimeError("Cannot distinguish the MultiDirectory keytab from local Kerberos state")
        owned.add(keytab)

    salt = root / "etc/salt"
    minion = salt / "minion"
    fingerprint = re.fullmatch(
        r"master_finger: [a-fA-F0-9:]+\nstartup_states: highstate\n?",
        _text(minion),
    )
    master = salt / "minion.d/master.conf"
    salt_id = salt / "minion_id"
    if (
        fingerprint
        and GUID.fullmatch(_text(salt_id).strip())
        and (saved.get("SALT_MINION_ID") == _text(salt_id).strip()
             or re.fullmatch(r"master: [0-9.]+\nmaster_type: str\n?", _text(master)))
    ):
        owned.update((minion, salt_id))
        if re.fullmatch(r"master: [0-9.]+\nmaster_type: str\n?", _text(master)):
            owned.add(master)
    salt_append = salt / "minion.append"
    if salt_append in owned and GUID.fullmatch(_text(salt_id).strip()) and (
        saved.get("SALT_MINION_ID") == _text(salt_id).strip()
    ):
        owned.add(salt_id)
    if minion in owned or salt_append in owned:
        settings = {
            "master.conf": r"master: [0-9.]+\nmaster_type: str\n?",
            "pkg_provider.conf": r"providers:\n  pkg: (?:aptpkg|yumpkg|pkg)\n?",
            "99-master-health.conf": (
                r"master_alive_interval: 10\nmaster_tries: -1\nretry_dns: 5\n?"
            ),
        }
        for name, pattern in settings.items():
            path = salt / "minion.d" / name
            if re.fullmatch(pattern, _text(path)):
                owned.add(path)
        salt_schedule = salt / "minion.d/schedule.conf"
        if _match(_text(salt_schedule), _text(assets / "salt/schedule.conf")):
            owned.add(salt_schedule)
        salt_unit = root / "etc/systemd/system/salt-minion.service.d/override.conf"
        if _match(
            _text(salt_unit),
            _text(assets / "systemd/salt-minion.service.d/override.conf"),
        ):
            owned.add(salt_unit)
    helper = root / "usr/local/sbin/md-cache-accountsservice-user"
    if _text(helper) == Path(__file__).with_name("accounts.py").read_text():
        owned.add(helper)
    target = root / "usr/local/libexec/multidirectory/md-gpupdate"
    if _text(target) == GPUPDATE:
        owned.add(target)
    link = root / "usr/local/bin/md-gpupdate"
    if target in owned and link.is_symlink() and link.resolve() == target:
        owned.add(link)

    for path in owned:
        if not _safe_parent(ctx, path):
            raise RuntimeError(f"Unsafe cleanup destination: {path}")
    return owned | markers


def detect(ctx):
    """Validate a conservative recovery plan without writing anything."""
    return bool(_paths(ctx))


def recover(ctx):
    """Back up and remove only positively identified local MultiDirectory files."""
    if ctx.dry_run:
        ctx.log("Dry run: conservative MultiDirectory recovery")
        return False
    base = folder(ctx)
    if (base / "pending").exists() or (base / "leaving").exists() or generations(ctx):
        raise RuntimeError("Native MultiDirectory history must be recovered first")
    paths = _paths(ctx)
    if not paths:
        return False

    root = ctx.root
    ssh_path = root / "etc/ssh/sshd_config.d/ssh_md.conf"
    resolved_path = root / "etc/systemd/resolved.conf.d/MultiDirectory.conf"
    sshd = shutil.which("sshd") if ssh_path in paths else None
    if ssh_path in paths and not sshd:
        raise RuntimeError("Cannot validate the SSH configuration without sshd")
    needs_resolved_restart = resolved_path in paths and _active(
        ctx, "systemd-resolved.service"
    )
    netplan = root / "etc/netplan/00-multidirectory-dns.yaml" in paths
    networkd = any(path.name == "00-multidirectory-dns.conf" for path in paths)
    if networkd and not shutil.which("networkctl"):
        raise RuntimeError("Cannot restore resolver settings without networkctl")
    if netplan and not shutil.which("netplan"):
        raise RuntimeError("Cannot restore resolver settings without Netplan")
    if sshd:
        ctx.run([sshd, "-t"])
    with transaction(ctx, retain=False):
        for path in sorted(paths):
            ctx.backup(path)
        # Journal DNS and service changes so an exception or an interrupted
        # operation can restore both files and running services.
        (ctx.backup_dir / "configured").touch()
        if root / "etc/sssd/sssd.conf" in paths and _active(ctx, "sssd.service"):
            ctx.run(["systemctl", "stop", "sssd.service"])
        if any(root / name in paths for name in ("etc/salt/minion", "etc/salt/minion.append")):
            (ctx.backup_dir / "salt").touch()
            if _active(ctx, UNIT):
                ctx.run(["systemctl", "stop", UNIT])
        if needs_resolved_restart:
            DNS(ctx)._remember("resolved", True)
        if netplan:
            DNS(ctx)._remember("netplan", True)
        if networkd:
            DNS(ctx)._remember("networkd_reload", True)
        for path in sorted(paths):
            path.unlink()
        if sshd:
            ctx.run([sshd, "-t"])
            for unit in ("ssh.service", "sshd.service"):
                if _active(ctx, unit):
                    ctx.run(["systemctl", "reload-or-restart", unit])
                    break
        if netplan:
            ctx.run(["netplan", "apply"])
        if networkd:
            ctx.run(["networkctl", "reload"])
        if needs_resolved_restart:
            ctx.run(["systemctl", "restart", "systemd-resolved.service"])
    ctx.log(f"Conservative local recovery completed. Backup: {ctx.backup_dir}")
    ctx.log("PAM, NSS, hostname and controller objects were preserved")
    return True
