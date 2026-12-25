"""Isolated adapter for the original Linux operations during migration."""

import os
import subprocess

from .runtime import BASE

ACTIONS = {
    "join": "run_configure_flow",
    "leave": "leave_domain_from_menu",
    "rejoin": "rejoin_domain",
    "renew-certificate": "renew_certificate_from_menu",
    "install": "install_packages",
}

# Only fixed function names from ACTIONS reach the shell. Pass user input as data.
ENTRY = """
set -uo pipefail
export JOIN_TO_DOMAIN_INTERNAL_DIR="$1"
export JOIN_TO_DOMAIN_SCRIPT_DIR="${1%/*}"
source "$1/lib/main.sh" || exit 1
DEBUG="$2"
setup_logging
"$3"
"""


def execute(ctx, action, language, server=None):
    operation = ACTIONS[action]
    if ctx.dry_run:
        ctx.log("dry-run: " + action)
        return 0
    env = dict(os.environ, MD_UI_LANG=language)
    if server:
        env["API_HOST"] = server
    return subprocess.call(
        ["/bin/bash", "-c", ENTRY, "mdjoin", str(BASE), str(int(ctx.debug)), operation],
        env=env,
    )
