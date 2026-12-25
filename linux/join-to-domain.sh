#!/usr/bin/env bash
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${1:-}" != "--bash" ]]; then
  if ! command -v python3 >/dev/null 2>&1; then
    printf '%s\n' '[ERROR] Python 3.8+ is required. Use --bash to run the Bash version.' >&2
    exit 127
  fi
  exec python3 -I -c '
import sys
if sys.version_info < (3, 8):
    sys.exit("Python 3.8+ is required. Use --bash to run the Bash version.")
sys.path.insert(0, sys.argv.pop(1))
from mdjoin.__main__ import main
sys.exit(main())
' "${SCRIPT_DIR}/.." "$@"
fi
shift

INTERNAL_DIR="${SCRIPT_DIR}/.join-to-domain"
MAIN_MODULE="${INTERNAL_DIR}/lib/main.sh"

if [[ ! -f "$MAIN_MODULE" ]]; then
  printf '[ERROR] Required internal component not found: %s\n' "$MAIN_MODULE" >&2
  exit 1
fi

export JOIN_TO_DOMAIN_SCRIPT_DIR="$SCRIPT_DIR"
export JOIN_TO_DOMAIN_INTERNAL_DIR="$INTERNAL_DIR"

. "$MAIN_MODULE"

main "$@"
