#!/usr/bin/env bash
set -Eeuo pipefail

root_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
. "$root_dir/linux/.join-to-domain/lib/configure/leave.sh"

run_leave() (
  local scenario="$1" answer="$2"
  local API_CONNECT_TIMEOUT=2 LOG_FILE=/dev/null
  local -a API_CURL_RESOLVE=()

  need_root() { :; }
  setup_logging() { :; }
  load_os_release() { :; }
  recoverable_incomplete_join_detected() { return 1; }
  need_cmd() { :; }
  load_active_backup() { :; }
  validate_join_backup() { :; }
  ui_text() { printf '%s' "$1"; }
  log() { :; }
  ok() { :; }
  info() { :; }
  warn() { :; }
  user_info() { [[ "$*" != "Domain leave cancelled" ]] || printf 'cancelled\n'; }
  load_join_env() { DOMAIN=md.test; API_HOST=md.test; }
  valid_api_host() { [[ "$1" == md.test ]]; }
  pin_api_host() { [[ "$scenario" != dns-failure ]]; }
  curl() {
    [[ "${*: -1}" == https://md.test/api/auth/ ]] || exit 3
    case "$scenario" in
      available) printf '405' ;;
      unavailable) printf '503' ;;
      timeout) return 28 ;;
      *) exit 3 ;;
    esac
  }
  read_tty() {
    printf 'confirm\n'
    printf -v "$1" '%s' "$answer"
  }
  install_md_server_certificate() { printf 'tls\n'; }
  validate_leave_credentials() { printf 'credentials\n'; }
  perform_authenticated_leave() { printf 'remote and local cleanup\n'; }
  perform_local_leave_cleanup() { printf 'local cleanup (%s)\n' "$1"; }

  leave_domain
)

[[ "$(run_leave available '')" == $'tls\ncredentials\nremote and local cleanup' ]]
[[ "$(run_leave unavailable 1)" == $'confirm\nlocal cleanup (offline)' ]]
[[ "$(run_leave timeout '')" == $'confirm\ncancelled' ]]
[[ "$(run_leave dns-failure 2)" == $'confirm\ncancelled' ]]
printf 'Leave availability tests passed\n'
