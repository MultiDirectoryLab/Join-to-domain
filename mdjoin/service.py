"""Temporary systemd changes limited to the Salt service."""
from contextlib import contextmanager
import os
import tempfile

UNIT = "salt-minion.service"


@contextmanager
def defer_start(ctx):
    """Mask only a new installation, never overwrite an administrator mask."""
    path = ctx.root / "run/systemd/system" / UNIT
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(path) or os.path.lexists(ctx.root / "etc/systemd/system" / UNIT):
        raise RuntimeError("Existing Salt unit or mask. Check systemctl status salt-minion")
    path.symlink_to("/dev/null")
    inode = path.lstat().st_ino
    try:
        ctx.run(["systemctl", "daemon-reload"])
        yield
    finally:
        if path.is_symlink() and path.lstat().st_ino == inode and os.readlink(path) == "/dev/null":
            path.unlink()
        ctx.run(["systemctl", "daemon-reload"])


def stop_for_join(ctx):
    state = ctx.run(["systemctl", "show", "-p", "ActiveState", "--value", UNIT]).stdout.strip()
    if state in ("inactive", "failed"):
        ctx.log("Salt already stopped")
        return
    directory = ctx.root / "run/systemd/system" / (UNIT + ".d")
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix="zz-mdjoin-", suffix=".conf") as tmp:
            tmp.write(b"[Service]\nTimeoutStopSec=15s\n")
            tmp.flush()
            ctx.run(["systemctl", "daemon-reload"])
            value = ctx.run(["systemctl", "show", "-p", "TimeoutStopUSec", "--value", UNIT])
            if value.stdout.strip() != "15s":
                raise RuntimeError("Salt stop timeout override not applied")
            ctx.run(["systemctl", "stop", UNIT])
            result = ctx.run(["systemctl", "show", "-p", "Result", "--value", UNIT])
            if result.stdout.strip() == "timeout":
                ctx.log("Salt stop timed out after 15s. Check journalctl -u salt-minion")
    finally:
        ctx.run(["systemctl", "daemon-reload"])
