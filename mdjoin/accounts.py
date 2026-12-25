#!/usr/bin/python3 -I
"""Cache eligible PAM users for AccountsService."""
import os
import pwd
import re
import tempfile
from pathlib import Path


def main():
    user = os.getenv("PAM_USER", "")
    if not user or user in (".", "..") or re.search(r"[/\x00]", user):
        return
    try:
        entry = pwd.getpwnam(user)
        if (entry.pw_name != user or entry.pw_uid < 1000 or user == "nobody"
                or user.startswith("systemd-") or not entry.pw_dir or entry.pw_dir == "/"
                or not entry.pw_shell or Path(entry.pw_shell).name in ("nologin", "false")):
            return
        directory = Path("/var/lib/AccountsService/users")
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            try:
                output.write(b"[User]\nSystemAccount=false\n")
                output.close()
                os.replace(output.name, directory / user)
            finally:
                if os.path.exists(output.name):
                    os.unlink(output.name)
    except (OSError, KeyError, ValueError):
        return


if __name__ == "__main__":
    main()
