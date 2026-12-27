"""Recoverable file and service journal for the Python backend."""

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .dns import DNS

SOCKETS = tuple(
    "sssd-" + name + ".socket" for name in ("nss", "pam", "pam-priv", "ssh", "sudo")
)
UNITS = SOCKETS + ("sssd.service", "salt-minion.service", "oddjobd.service")
SSH_CONFIG = "etc/ssh/sshd_config.d/ssh_md.conf"


def track_sssd_cache(ctx, domain):
    """Record only artifacts owned by this domain and SSSD's shared maps."""
    root = ctx.root / "var/lib/sss"
    for filename in (
        "config.ldb",
        "cache_" + domain + ".ldb",
        "timestamps_" + domain + ".ldb",
        "ccache_" + domain.upper(),
    ):
        ctx.backup(root / "db" / filename)
    for filename in ("passwd", "group", "initgroups", "sid"):
        ctx.backup(root / "mc" / filename)


def disable_sockets(ctx):
    services = json.loads((ctx.backup_dir / "services.json").read_text())
    for unit in SOCKETS:
        if unit not in services or services[unit][0] in ("masked", "masked-runtime"):
            continue
        enabled = services[unit][0]
        ctx.run(["systemctl", "stop", unit])
        if enabled == "enabled":
            ctx.run(["systemctl", "disable", unit])
        elif enabled == "enabled-runtime":
            ctx.run(["systemctl", "disable", "--runtime", unit])
        ctx.run(["systemctl", "mask", unit])


def _reload_active_ssh(ctx):
    for unit in ("sshd.service", "ssh.service"):
        result = ctx.run(["systemctl", "is-active", "--quiet", unit], check=False)
        if result.returncode:
            continue
        ctx.run(["sshd", "-t"])
        ctx.run(["systemctl", "reload", unit])
        return


def _restore_enablement(ctx, unit, enabled):
    if unit in SOCKETS and enabled != "masked":
        ctx.run(["systemctl", "unmask", unit])
        if enabled == "masked-runtime":
            ctx.run(["systemctl", "mask", "--runtime", unit])
    if enabled == "enabled-runtime":
        ctx.run(["systemctl", "disable", unit])
        ctx.run(["systemctl", "enable", "--runtime", unit])
    elif enabled in ("enabled", "disabled"):
        command = "enable" if enabled == "enabled" else "disable"
        ctx.run(["systemctl", command, unit])


def atomic(path, text):
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as out:
        out.write(text.encode())
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def folder(ctx):
    return ctx.root / "etc/MultiDirectory/python"


def generations(ctx):
    index = folder(ctx) / "index.json"
    if not index.exists():
        return []
    entries = json.loads(index.read_text())
    for name in entries:
        if not name.startswith("snapshot-") or "/" in name:
            raise ValueError("Invalid snapshot reference")
    return entries


def snapshot(ctx):
    services = {}
    for unit in UNITS:
        result = ctx.run(
            [
                "systemctl",
                "show",
                unit,
                "-p",
                "LoadState",
                "-p",
                "UnitFileState",
                "-p",
                "ActiveState",
            ],
            check=False,
        )
        props = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        if props.get("LoadState") == "not-found":
            continue
        if result.returncode or not all(
            props.get(k) for k in ("UnitFileState", "ActiveState")
        ):
            raise RuntimeError("Cannot snapshot " + unit)
        services[unit] = [props["UnitFileState"], props["ActiveState"]]
    return services


def restore(ctx, directory, resume=True):
    ctx.backup_dir = directory
    services = json.loads((directory / "services.json").read_text())
    records = json.loads((directory / "files.json").read_text())
    ctx._files = {}
    for name, existed in records:
        if not name or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("Invalid backup path")
        saved = directory / "files" / name
        if existed and not (saved.is_file() or saved.is_dir() or saved.is_symlink()):
            raise RuntimeError("Missing backup " + name)
        ctx._files[ctx.root / name] = saved if existed else None
    if not (directory / "configured").exists():
        services = {}
    if not (directory / "salt").exists():
        services.pop("salt-minion.service", None)
    for unit in services:
        if unit not in UNITS:
            raise ValueError("Invalid service")
        if unit in ("sssd.service", "salt-minion.service"):
            ctx.run(["systemctl", "stop", unit])
    trust = [
        p
        for p in ctx._files
        if p.name.startswith("multidirectory-") and p.suffix == ".crt"
    ]
    restore_ssh = (ctx.root / SSH_CONFIG) in ctx._files
    dns = DNS(ctx)
    dns_data = dns.before_restore()
    ctx.restore()
    if restore_ssh:
        _reload_active_ssh(ctx)
    from .pam import verify_restored

    verify_restored(ctx)
    if (directory / "syslog-ng").exists():
        ctx.run(["syslog-ng", "--syntax-only"])
        ctx.run(["systemctl", "reload", "syslog-ng"])
    dns.restore(dns_data)
    if trust:
        ctx.run(
            ["update-ca-certificates"]
            if "ca-certificates" in trust[0].parts
            else ["update-ca-trust", "extract"]
        )
    ctx.run(["systemctl", "daemon-reload"])
    if not resume:
        return
    for unit, (enabled, active) in services.items():
        _restore_enablement(ctx, unit, enabled)
        if active == "active":
            ctx.run(["systemctl", "start", unit])
        elif active == "inactive":
            ctx.run(["systemctl", "stop", unit])


def recover(ctx):
    base = folder(ctx)
    pending = base / "pending"
    if (base / "leaving").exists():
        return unwind(ctx)
    if not pending.exists():
        return
    name = pending.read_text()
    if "/" in name or not name.startswith("snapshot-"):
        raise ValueError("Invalid pending transaction")
    if name not in generations(ctx):
        restore(ctx, base / name)
    pending.unlink()


@contextmanager
def transaction(ctx, *, retain=True):
    """Keep rollback data on disk, optionally publishing a membership generation."""
    base = folder(ctx)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        base.is_symlink()
        or base.stat().st_uid != os.geteuid()
        or base.stat().st_mode & 0o077
    ):
        raise PermissionError("Unsafe snapshot directory")
    if (base / "pending").exists():
        raise RuntimeError("Run mdjoin recover first")
    entries = generations(ctx)
    directory = Path(tempfile.mkdtemp(prefix="snapshot-", dir=str(base)))
    ctx.backup_dir = directory
    ctx._files.clear()
    atomic(directory / "services.json", json.dumps(snapshot(ctx)))
    atomic(directory / "files.json", "[]")
    atomic(base / "pending", directory.name)
    try:
        yield
        if retain:
            atomic(base / "index.json", json.dumps(entries + [directory.name]))
    except BaseException:
        ctx.phase("rollback")
        ctx.log("Restoring local state. Remote changes may remain.")
        recover(ctx)
        raise
    (base / "pending").unlink()


def unwind(ctx):
    entries = generations(ctx)
    marker = folder(ctx) / "leaving"
    marker.touch()
    while entries:
        restore(ctx, folder(ctx) / entries[-1], resume=len(entries) == 1)
        entries.pop()
        atomic(folder(ctx) / "index.json", json.dumps(entries))
    marker.unlink()
