"""Run a real mdjoin lifecycle on a disposable Linux client with systemd."""
import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

from mdjoin.runtime import Context
from mdjoin.state import status


def active(unit):
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", unit], check=False
    ).returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server")
    parser.add_argument("--domain-user", help="Require NSS lookup of this domain account")
    parser.add_argument("--install", choices=("enterprise", "community"))
    args = parser.parse_args()
    if os.geteuid() != 0 or Path("/proc/1/comm").read_text().strip() != "systemd":
        parser.error("Use a disposable client running systemd as PID 1 and run as root")
    ctx = Context()
    if status(ctx)["state"] != "no_record":
        parser.error("Client already has membership or an interrupted operation")

    files = [Path("/etc") / name for name in ("hostname", "resolv.conf", "krb5.keytab")]

    def fingerprint(path):
        link = os.readlink(path) if path.is_symlink() else None
        return link, path.read_bytes() if path.is_file() else None

    before = {path: fingerprint(path) for path in files}

    def run(*options):
        subprocess.run([sys.executable, "-m", "mdjoin", *options], check=True)

    def verify_membership():
        membership = status(ctx)
        if membership["state"] != "recorded" or not active("sssd.service"):
            raise RuntimeError("Membership or SSSD check failed")
        if membership.get("with_salt") == "1":
            deadline = time.monotonic() + 30
            while not active("salt-minion.service") and time.monotonic() < deadline:
                time.sleep(2)
            if not active("salt-minion.service"):
                raise RuntimeError("Salt service check failed")
        if args.domain_user:
            subprocess.run(["getent", "passwd", args.domain_user], check=True)
        print(f"Verified membership in {membership['domain']}", flush=True)

    if args.install:
        run("install", "--edition", args.install)
    run("join", "--server", args.server)
    verify_membership()
    run("rejoin", "--server", args.server)
    verify_membership()
    run("leave")
    if status(ctx)["state"] != "no_record":
        raise RuntimeError("Membership remains after Leave")
    changed = [str(path) for path in files if fingerprint(path) != before[path]]
    if changed:
        raise RuntimeError("Files differ after Leave: " + ", ".join(changed))
    print("Join, Rejoin, Leave and restoration passed", flush=True)


if __name__ == "__main__":
    main()
