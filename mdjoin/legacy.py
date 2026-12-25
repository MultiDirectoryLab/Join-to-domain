"""Read the Bash version 1 backup manifest without evaluating shell code."""
import os
import re
import shlex
import stat
from pathlib import Path


def manifest(source):
    """Return a map of absolute destination paths to relative snapshots."""
    fields = {}
    for line in source.read_text().splitlines():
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
        if not path.is_absolute() or ".." in path.parts or path in records:
            raise ValueError("Invalid Bash restore destination")
        if path.parts[1:2] not in (("etc",), ("usr",), ("var",)):
            raise ValueError("Unsupported Bash restore destination")
        rel = Path("files", *path.parts[1:])
        if fields.get(key + "_BACKUP") != str(rel):
            raise ValueError("Invalid Bash snapshot path")
        existed = fields.get(key + "_EXISTED")
        if existed not in ("0", "1"):
            raise ValueError("Missing Bash snapshot flag")
        if existed == "1":
            saved = source.parent / rel
            if (source.parent.resolve() not in saved.parent.resolve().parents
                    or not os.path.lexists(saved)):
                raise ValueError("Missing or escaping Bash snapshot")
        records[path] = rel if existed == "1" else None
    if not records:
        raise ValueError("Empty Bash backup")
    return records


def original(ctx):
    """Read the Bash original backup pointer in the managed backup directory."""
    base = ctx.root / "etc/MultiDirectory"
    pointer = base / "state/original-backup"
    raw = Path(pointer.read_text().strip())
    if raw.parent != Path("/etc/MultiDirectory/backups") or not raw.name.startswith("join-"):
        raise ValueError("Invalid original backup pointer")
    folder = base / "backups" / raw.name
    for path in (base, pointer.parent, pointer, folder.parent, folder, folder / "manifest.env"):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError("Unsafe Bash backup metadata")
    return manifest(folder / "manifest.env")

def adopt(ctx):
    """Import an intact Bash join without changing running system settings."""
    import json
    from .state import status
    from .transaction import UNITS, atomic, folder, generations

    if generations(ctx) or status(ctx)["state"] != "recorded":
        return False
    records = original(ctx)
    base = ctx.root / "etc/MultiDirectory"
    source = base / "backups" / Path((base / "state/original-backup").read_text().strip()).name
    services = {}
    service_file = source / "domain-services.state"
    if service_file.exists():
        for line in service_file.read_text().splitlines():
            unit, enabled, active = line.split("|")
            if unit in UNITS:
                services[unit] = [enabled, active]
    sockets = base / "state/sssd-sockets.state"
    if sockets.exists():
        for line in sockets.read_text().splitlines():
            unit, enabled, active = line.split("|")
            if unit in UNITS:
                services[unit] = [enabled, active]
    network = base / "state/networkmanager-dns.env"
    runtime = {}
    hostname = source / "files/etc/hostname"
    if hostname.is_file() and not hostname.is_symlink():
        runtime["hostname"] = [hostname.read_text().strip(), ""]
    if network.exists():
        from .state import parse

        data = parse(network.read_text())
        uuid = data["CONNECTION_UUID"]
        if not re.fullmatch(r"[a-fA-F0-9-]{36}", uuid):
            raise ValueError("Invalid NetworkManager connection identifier")
        runtime["nm"] = [uuid, {setting: data[key] for setting, key in (
            ("ipv4.dns", "IPV4_DNS"),
            ("ipv4.ignore-auto-dns", "IPV4_IGNORE_AUTO_DNS"),
            ("ipv4.dns-priority", "IPV4_DNS_PRIORITY"),
            ("ipv6.ignore-auto-dns", "IPV6_IGNORE_AUTO_DNS"),
        )}]
    target = folder(ctx)
    target.mkdir(mode=0o700, exist_ok=True)
    if target.is_symlink() or target.stat().st_uid != os.geteuid() or target.stat().st_mode & 0o077:
        raise ValueError("Unsafe Python backup directory")
    import tempfile

    snapshot = Path(tempfile.mkdtemp(prefix="snapshot-", dir=str(target)))
    files = []
    for destination, backup in records.items():
        relative = destination.relative_to("/")
        files.append([str(relative), backup is not None])
        if backup is not None:
            output = snapshot / backup
            output.parent.mkdir(parents=True, exist_ok=True)
            ctx.run(["cp", "-a", "--", str(source / backup), str(output)])
    for name in ("join.env", "original-backup", "sssd-sockets.state", "networkmanager-dns.env"):
        relative = "etc/MultiDirectory/state/" + name
        if [relative, True] not in files and [relative, False] not in files:
            files.append([relative, False])
    atomic(snapshot / "files.json", json.dumps(files))
    atomic(snapshot / "services.json", json.dumps(services))
    atomic(snapshot / "dns-runtime.json", json.dumps(runtime))
    for marker in ("configured", "salt"):
        (snapshot / marker).touch()
    if (source / "authselect.valid").is_file():
        (snapshot / "authselect.valid").touch()
    atomic(target / "index.json", json.dumps([snapshot.name]))
    return True
