"""Read the Bash version 1 backup manifest without evaluating shell code."""
import os
import re
import shlex
import stat
from pathlib import Path

from .state import parse


class NoUsableBackup(ValueError):
    """No readable and complete legacy backup was found."""


class UnsafeBackup(ValueError):
    """Backup metadata failed an ownership or path safety check."""


def present(path):
    return os.path.lexists(path)


def manifest(source):
    """Return a map of absolute destination paths to relative snapshots."""
    fields = {}
    for line in trusted_text(source).splitlines():
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Z0-9_]+", key):
            raise ValueError("Invalid Bash backup manifest line")
        if key in fields:
            raise ValueError("Duplicate Bash backup manifest field")
        words = shlex.split(value)
        if len(words) > 1:
            raise ValueError("Invalid Bash backup manifest value")
        fields[key] = words[0] if words else ""
    if fields.get("BACKUP_VERSION") != "1":
        raise ValueError("Unsupported Bash backup version")
    records = {}
    for field in fields:
        if not (field.startswith("FILE_") and field.endswith("_PATH")):
            continue
        key = field[:-5]
        path = Path(fields[field])
        if not path.is_absolute() or ".." in path.parts or path in records or len(path.parts) < 3:
            raise UnsafeBackup("Invalid Bash restore destination")
        if path.parts[1:2] not in (("etc",), ("usr",), ("var",)):
            raise UnsafeBackup("Unsupported Bash restore destination")
        rel = Path("files", *path.parts[1:])
        if fields.get(key + "_BACKUP") != str(rel):
            raise UnsafeBackup("Invalid Bash snapshot path")
        existed = fields.get(key + "_EXISTED")
        if existed not in ("0", "1"):
            raise ValueError("Missing Bash snapshot flag")
        if existed == "1":
            saved = source.parent / rel
            if source.parent.resolve() not in saved.parent.resolve().parents:
                raise UnsafeBackup("Escaping Bash snapshot")
            if not present(saved):
                raise ValueError("Missing Bash snapshot")
        records[path] = rel if existed == "1" else None
    if not records:
        raise ValueError("Empty Bash backup")
    return records


def trusted(path):
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise UnsafeBackup(f"Unsafe Bash backup metadata: {path}")


def trusted_text(path):
    trusted(path)
    if not path.is_file():
        raise UnsafeBackup(f"Expected regular Bash backup metadata: {path}")
    return path.read_text()


def locate(ctx, active=False):
    base = ctx.root / "etc/MultiDirectory"
    state = base / "state"
    for path in (base, state):
        if not present(path):
            raise NoUsableBackup("No Bash state directory")
        trusted(path)
        if not path.is_dir():
            raise UnsafeBackup(f"Expected Bash state directory: {path}")
    pointer = state / ("active-backup" if active else "original-backup")
    join = state / ("transaction.env" if active else "join.env")
    errors = []
    visited = set()
    for reference in (pointer, join):
        if not present(reference):
            continue
        try:
            contents = trusted_text(reference)
            if reference == pointer:
                value = contents.strip()
            else:
                value = parse(contents).get("OPERATION_BACKUP" if active else "BACKUP_DIR", "")
            if not value or value in visited:
                continue
            visited.add(value)
            raw = Path(value)
            prefixes = ("join-", "rejoin-") if active else ("join-",)
            if raw.parent != Path("/etc/MultiDirectory/backups") or not raw.name.startswith(prefixes):
                raise ValueError("Invalid Bash backup reference")
            folder = base / "backups" / raw.name
            for path in (folder.parent, folder, folder / "manifest.env"):
                trusted(path)
            return folder, manifest(folder / "manifest.env")
        except UnsafeBackup:
            raise
        except (OSError, ValueError) as error:
            errors.append(str(error))
    if not active and (state / "manifest").is_file() and (state / "backups").is_dir():
        trusted(state / "manifest")
        trusted(state / "backups")
        records = {}
        for name in (state / "manifest").read_text().splitlines():
            if not name:
                continue
            path = Path(name)
            if not path.is_absolute() or ".." in path.parts or path.parts[1:2] not in (
                ("etc",), ("usr",), ("var",)
            ) or path in (Path("/etc"), Path("/usr"), Path("/var")):
                raise UnsafeBackup("Unsafe flat Bash backup destination")
            if path == base or path.parts[:3] == ("/", "etc", "MultiDirectory"):
                continue
            candidate = Path("backups") / name.replace("/", "__")
            records[path] = candidate if os.path.lexists(state / candidate) else None
        if records:
            return state, records
    detail = ": " + "; ".join(errors) if errors else ""
    raise NoUsableBackup("No complete Bash backup" + detail)


def original(ctx):
    return locate(ctx)[1]


def adopt(ctx):
    from .state import status
    from .transaction import atomic, folder, generations
    import json

    if generations(ctx) or status(ctx)["state"] != "recorded":
        return False
    source, records = locate(ctx)
    snapshot = import_snapshot(ctx, source, records)
    atomic(folder(ctx) / "index.json", json.dumps([snapshot.name]))
    return True


def recover(ctx):
    from .state import status
    from .transaction import generations, restore

    phase = status(ctx)["state"]
    if phase != "interrupted" and (phase != "invalid" or generations(ctx)):
        return False
    active = phase == "interrupted"
    source, records = locate(ctx, active=active)
    restore(ctx, import_snapshot(ctx, source, records, active=active))
    state = ctx.root / "etc/MultiDirectory/state"
    for marker in ("active-backup", "transaction.env", "rollback-in-progress"):
        path = state / marker
        if path.exists():
            path.unlink()
    return True


def import_alt_runtime(source, records, runtime):
    hostname = source / "alt-hostname.env"
    if present(hostname):
        values = parse(trusted_text(hostname))
        names = [values.get("ALT_RUNTIME_HOSTNAME", ""), values.get("ALT_NM_HOSTNAME", "")]
        if not names[0] or any(
            name and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,253}", name)
            for name in names
        ):
            raise UnsafeBackup("Invalid ALT hostname metadata")
        runtime["hostname"] = names

    alt_dns = source / "alt-dns"
    if not present(alt_dns):
        return False
    trusted(alt_dns)
    if not alt_dns.is_dir():
        raise UnsafeBackup("Expected ALT DNS backup directory")
    for snapshot in sorted(alt_dns.iterdir()):
        trusted(snapshot)
        iface = snapshot.name
        if not snapshot.is_dir() or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.:-]*", iface):
            raise UnsafeBackup("Invalid ALT DNS interface backup")
        if Path(f"/etc/net/ifaces/{iface}/resolv.conf") not in records:
            raise ValueError("Missing ALT interface configuration in Bash backup")
        existed = trusted_text(snapshot / "runtime.existed").strip()
        if existed not in ("0", "1"):
            raise ValueError("Invalid ALT DNS backup existence flag")
        runtime[f"source:{iface}.multidirectory"] = (
            trusted_text(snapshot / "runtime.conf") if existed == "1" else None
        )
        unit = f"multidirectory-dns-{iface}.service"
        enabled, active = snapshot / "service.enabled", snapshot / "service.active"
        if present(enabled) or present(active):
            if (Path("/etc/systemd/system") / unit) not in records:
                raise ValueError("Missing ALT DNS service file in Bash backup")
            unit_state = trusted_text(enabled).strip()
            active_state = trusted_text(active).strip()
            if unit_state not in (
                "enabled", "enabled-runtime", "disabled", "not-found", "static", "indirect"
            ) or active_state not in ("active", "inactive", "failed", "activating", "deactivating"):
                raise ValueError("Invalid ALT DNS service backup state")
            runtime[f"unit:{unit}"] = [unit_state, active_state]
    return True


def import_dns_dropins(ctx, records, runtime, operation_only):
    """Track Bash DNS files and refresh the network manager after restoration."""
    netplan = Path("/etc/netplan/00-multidirectory-dns.yaml")
    networkd = "/etc/systemd/network/*.network.d/00-multidirectory-dns.conf"
    records = dict(records)
    if not operation_only:
        candidates = [ctx.root / netplan.relative_to("/")]
        candidates.extend(ctx.root.glob(networkd.lstrip("/")))
        for path in candidates:
            target = Path("/") / path.relative_to(ctx.root)
            if target in records or not path.is_file() or path.is_symlink() or path.parent.is_symlink():
                continue
            if b"# Managed by MULTIDIRECTORY DNS" in path.read_bytes().splitlines():
                # Bash Rejoin may create this file after the initial snapshot.
                records[target] = None
    if netplan in records:
        runtime["netplan"] = True
    if any(path.match(networkd) for path in records):
        runtime["networkd_reload"] = True
    return records


def import_snapshot(ctx, source, records, active=False):
    import json
    from .transaction import UNITS, atomic, folder

    base = ctx.root / "etc/MultiDirectory"
    operation_only = active and source.name.startswith("rejoin-")
    services = {}
    service_file = source / "domain-services.state"
    if present(service_file):
        for line in trusted_text(service_file).splitlines():
            unit, enabled, service_active = line.split("|")
            if unit in UNITS:
                services[unit] = [enabled, service_active]
    sockets = base / "state/sssd-sockets.state"
    if present(sockets):
        for line in trusted_text(sockets).splitlines():
            unit, enabled, service_active = line.split("|")
            if unit in UNITS:
                services[unit] = [enabled, service_active]
    network = base / "state/networkmanager-dns.env"
    if operation_only:
        network = source / "networkmanager-dns.env"
    runtime = {}
    hostname_backup = records.get(Path("/etc/hostname"))
    hostname = source / hostname_backup if hostname_backup else source
    if hostname.is_file() and not hostname.is_symlink():
        runtime["hostname"] = [hostname.read_text().strip(), ""]
    if present(network):
        data = parse(trusted_text(network))
        uuid = data["CONNECTION_UUID"]
        if not re.fullmatch(r"[a-fA-F0-9-]{36}", uuid):
            raise ValueError("Invalid NetworkManager connection identifier")
        runtime["nm"] = [uuid, {setting: data[key] for setting, key in (
            ("ipv4.dns", "IPV4_DNS"),
            ("ipv4.ignore-auto-dns", "IPV4_IGNORE_AUTO_DNS"),
            ("ipv4.dns-priority", "IPV4_DNS_PRIORITY"),
            ("ipv6.ignore-auto-dns", "IPV6_IGNORE_AUTO_DNS"),
        )}]
    alt_dns = import_alt_runtime(source, records, runtime)
    records = import_dns_dropins(ctx, records, runtime, operation_only)
    target = folder(ctx)
    target.mkdir(mode=0o700, exist_ok=True)
    if target.is_symlink() or target.stat().st_uid != os.geteuid() or target.stat().st_mode & 0o077:
        raise ValueError("Unsafe Python backup directory")
    import tempfile

    snapshot = Path(tempfile.mkdtemp(prefix="snapshot-", dir=str(target)))
    files = []
    for destination, backup in records.items():
        if alt_dns and destination == Path("/etc/resolv.conf"):
            # resolvconf rebuilds this file from its registered sources.
            continue
        relative = destination.relative_to("/")
        files.append([str(relative), backup is not None])
        if backup is not None:
            output = snapshot / "files" / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            ctx.run(["cp", "-a", "--", str(source / backup), str(output)])
    for name in ("join.env", "original-backup", "sssd-sockets.state", "networkmanager-dns.env"):
        relative = "etc/MultiDirectory/state/" + name
        if not operation_only and [relative, True] not in files and [relative, False] not in files:
            files.append([relative, False])
    atomic(snapshot / "files.json", json.dumps(files))
    atomic(snapshot / "services.json", json.dumps(services))
    atomic(snapshot / "dns-runtime.json", json.dumps(runtime))
    for marker in ("configured", "salt"):
        (snapshot / marker).touch()
    if (source / "authselect.valid").is_file():
        (snapshot / "authselect.valid").touch()
    return snapshot
