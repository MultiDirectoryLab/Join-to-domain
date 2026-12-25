"""Install and configure an Enterprise minion using the pinned API address."""

import ipaddress
import os
import re
import shutil
import stat
import subprocess
import time

from .packages import Packages
from .service import UNIT, stop_for_join

GUID = re.compile(
    r"[\da-f]{8}-[\da-f]{4}-[1-5][\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}",
    re.IGNORECASE | re.ASCII,
)
GPUPDATE = """#!/usr/bin/python3
import os
import sys

os.environ.setdefault("PYTHONWARNINGS", "ignore")
os.execlp("salt-call", "salt-call", "--state-output=changes", "--state-verbose=False",
          "state.highstate", *sys.argv[1:])
"""


def _remove_conflicts(ctx, directory):
    """Keep unrelated directives, including nested IDs inside schedules."""
    for path in directory.rglob("*.conf"):
        if path == directory / "master.conf" or path.is_symlink() or not path.is_file():
            continue
        original = path.read_text()
        kept = []
        in_master = False
        for line in original.splitlines(keepends=True):
            if in_master and re.match(r"^\s*-\s+", line):
                continue
            if not line.strip() or line.lstrip().startswith("#"):
                kept.append(line)
                continue
            in_master = bool(re.match(r"^master\s*:", line))
            if not in_master and not re.match(
                r"^(master_type|master_finger|id)\s*:", line
            ):
                kept.append(line)
        updated = "".join(kept)
        if updated != original:
            metadata = path.stat()
            ctx.write(path, updated, stat.S_IMODE(metadata.st_mode))
            os.chown(path, metadata.st_uid, metadata.st_gid)


def _install_tools(ctx):
    target = ctx.root / "usr/local/libexec/multidirectory/md-gpupdate"
    link = ctx.root / "usr/local/bin/md-gpupdate"
    ctx.write(target, GPUPDATE, 0o755)
    ctx.backup(link)
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.is_file():
        link.unlink()
    link.symlink_to(target)
    module = ctx.assets / "_modules/pkg.py"
    if module.is_file():
        ctx.write(
            ctx.root / "var/cache/salt/minion/extmods/modules/pkg.py",
            module.read_bytes(),
            0o644,
        )
        if shutil.which("salt-call"):
            result = ctx.run(
                ["salt-call", "--local", "saltutil.refresh_modules"], check=False
            )
            if result.returncode:
                ctx.log("Salt will load pkg.py on restart")
    else:
        ctx.log("Salt extension pkg.py missing")


def _settings(ctx, address, guid, fingerprint):
    base = ctx.root / "etc/salt"
    conf = base / "minion.d"
    packages = Packages(ctx)
    provider = (
        "pkg"
        if packages.alt
        else "aptpkg"
        if packages.manager == "apt-get"
        else "yumpkg"
    )
    _remove_conflicts(ctx, conf)
    ctx.write(conf / "master.conf", f"master: {address}\nmaster_type: str\n", 0o644)
    ctx.write(
        base / "minion", f"master_finger: {fingerprint}\nstartup_states: highstate\n"
    )
    ctx.write(base / "minion_id", guid + "\n", 0o644)
    ctx.write(conf / "pkg_provider.conf", f"providers:\n  pkg: {provider}\n", 0o644)
    ctx.write(
        conf / "99-master-health.conf",
        "master_alive_interval: 10\nmaster_tries: -1\nretry_dns: 5\n",
        0o644,
    )
    ctx.write(
        conf / "schedule.conf", (ctx.assets / "salt/schedule.conf").read_text(), 0o644
    )


def _start(ctx):
    ctx.run(["systemctl", "daemon-reload"])
    ctx.run(["systemctl", "enable", UNIT], check=False)
    ctx.run(["systemctl", "start", UNIT])


def _confirm(ctx, address):
    ctx.phase("salt.connection")
    deadline = time.monotonic() + 45
    for attempt in range(45):
        if time.monotonic() >= deadline:
            break
        if attempt:
            time.sleep(1)
        if ctx.run(["systemctl", "is-active", "--quiet", UNIT], check=False).returncode:
            continue
        try:
            result = ctx.run(
                ["salt-call", "--local", "--out=txt", "status.master", address],
                timeout=6,
                check=False,
            )
        except subprocess.TimeoutExpired:
            continue
        if not result.returncode and re.search(
            r"(^|:)\s*true\s*$", result.stdout, re.MULTILINE | re.IGNORECASE
        ):
            return True
    ctx.log("Check Salt master connectivity on TCP ports 4505 and 4506")
    return False


def configure(ctx, client, hostname, domain, dn):
    """Return the accepted minion ID. The caller handles service and file rollback."""
    if ctx.dry_run:
        ctx.log(f"Configure Salt for {hostname}.{domain}")
        return None
    if not shutil.which("salt-minion") or not shutil.which("salt-call"):
        raise RuntimeError("Install salt-minion and salt-call before joining")
    address = str(ipaddress.IPv4Address(client.ip))
    ctx.phase("salt.identity")
    fingerprint = client.salt_key()
    guid = client.guid(dn)
    if not GUID.fullmatch(guid or ""):
        raise ValueError("Invalid computer objectGUID")
    if not re.fullmatch(r"[a-fA-F0-9]+(?::[a-fA-F0-9]+)*", fingerprint or ""):
        raise ValueError("Invalid Salt master fingerprint")
    base = ctx.root / "etc/salt"
    identity = base / "minion_id"
    previous = identity.read_text().strip() if identity.is_file() else ""
    # The bundled service defaults to KillMode=process. Apply the drop-in before stopping.
    override = "systemd/salt-minion.service.d/override.conf"
    ctx.write(
        ctx.root / "etc/systemd/system/salt-minion.service.d/override.conf",
        (ctx.assets / override).read_text(),
        0o644,
    )
    ctx.run(["systemctl", "daemon-reload"])
    ctx.phase("salt.stop")
    stop_for_join(ctx)
    if (
        shutil.which("pgrep")
        and not ctx.run(["pgrep", "-x", "salt-minion"], check=False).returncode
    ):
        raise RuntimeError("Salt minion still running after service stop")
    ctx.phase("salt.settings")
    # Preserve the existing keypair. Salt creates some files on first start.
    pki = base / "pki/minion"
    for name in ("minion.pem", "minion.pub", "minion_master.pub"):
        ctx.backup(pki / name)
    ctx.backup(base / "minion.d/_schedule.conf")
    _settings(ctx, address, guid, fingerprint)
    _install_tools(ctx)
    if previous != guid and GUID.fullmatch(previous):
        try:
            client.salt_delete(previous)
        except (OSError, RuntimeError):
            ctx.log("Previous Salt minion key could not be removed")
    ctx.phase("salt.start")
    _start(ctx)
    ctx.phase("salt.accept")
    ctx.log("Checking Salt key and master connection")
    client.salt_accept(guid, connected=lambda: _confirm(ctx, address))
    return guid
