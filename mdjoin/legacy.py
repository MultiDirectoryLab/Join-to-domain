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
        if not path.is_absolute() or ".." in path.parts or path in records or len(path.parts) < 3:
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


def trusted(path):
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"Unsafe Bash backup metadata: {path}")


def locate(ctx, active=False):
    from .state import parse

    base = ctx.root / "etc/MultiDirectory"
    state = base / "state"
    trusted(base)
    trusted(state)
    pointer = state / ("active-backup" if active else "original-backup")
    references = []
    if pointer.exists():
        trusted(pointer)
        references.append(pointer.read_text().strip())
    join = state / ("transaction.env" if active else "join.env")
    if join.exists():
        trusted(join)
        references.append(parse(join.read_text()).get(
            "OPERATION_BACKUP" if active else "BACKUP_DIR", ""))
    errors = []
    for value in dict.fromkeys(filter(None, references)):
        try:
            raw = Path(value)
            prefixes = ("join-", "rejoin-") if active else ("join-",)
            if raw.parent != Path("/etc/MultiDirectory/backups") or not raw.name.startswith(prefixes):
                raise ValueError("Invalid Bash backup reference")
            folder = base / "backups" / raw.name
            for path in (folder.parent, folder, folder / "manifest.env"):
                trusted(path)
            return folder, manifest(folder / "manifest.env")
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
                raise ValueError("Unsafe flat Bash backup destination")
            if path == base or path.parts[:3] == ("/", "etc", "MultiDirectory"):
                continue
            candidate = Path("backups") / name.replace("/", "__")
            records[path] = candidate if os.path.lexists(state / candidate) else None
        if records:
            return state, records
    raise ValueError("No complete Bash backup. " + "; ".join(errors))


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
    from .transaction import restore

    if status(ctx)["state"] != "interrupted":
        return False
    source, records = locate(ctx, active=True)
    restore(ctx, import_snapshot(ctx, source, records, active=True))
    state = ctx.root / "etc/MultiDirectory/state"
    for marker in ("active-backup", "transaction.env", "rollback-in-progress"):
        path = state / marker
        if path.exists():
            path.unlink()
    return True


def import_snapshot(ctx, source, records, active=False):
    import json
    from .transaction import UNITS, atomic, folder

    base = ctx.root / "etc/MultiDirectory"
    operation_only = active and source.name.startswith("rejoin-")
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
    if operation_only:
        network = source / "networkmanager-dns.env"
    runtime = {}
    hostname_backup = records.get(Path("/etc/hostname"))
    hostname = source / hostname_backup if hostname_backup else source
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
