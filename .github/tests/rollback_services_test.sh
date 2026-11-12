#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TMP_ROOT"' EXIT

(
  . "$ROOT_DIR/linux/.join-to-domain/lib/configure/common.sh"
  . "$ROOT_DIR/linux/.join-to-domain/lib/configure/leave.sh"
  MD_BACKUP_DIR="$TMP_ROOT/backup"
  MD_STATE_DIR="$TMP_ROOT/state"
  MD_MANIFEST="$TMP_ROOT/manifest"
  MD_JOIN_ENV="$MD_STATE_DIR/join.env"
  MD_ROLLBACK_MARKER="$MD_STATE_DIR/rollback-in-progress"
  LOG_FILE="$TMP_ROOT/log"
  EVENTS="$TMP_ROOT/events"
  mkdir -p "$MD_BACKUP_DIR" "$MD_STATE_DIR"
  : > "$MD_MANIFEST"
  : > "$EVENTS"
  log() { :; }
  warn() { :; }
  activity_stop() { :; }
  systemctl() {
    if [[ "$1" == show ]]; then
      printf 'LoadState=loaded\nActiveState=active\nUnitFileState=enabled\n'
    else
      printf '%s\n' "$*" >> "$EVENTS"
      [[ "${SERVICE_FAILURE:-0}" -eq 0 ]]
    fi
  }
  snapshot_domain_service_state
  grep -Fxq 'salt-minion.service|enabled|active' "$MD_BACKUP_DIR/domain-services.state"
  # TLS/DNS failure: preserve active services and pre-existing SSSD caches.
  remove_managed_files() { :; }
  restore_backups() { :; }
  cleanup_domain_state() { printf 'preserve-cache=%s\n' "$MD_PRESERVE_SSSD_CACHE" >> "$EVENTS"; }
  validate_restored_system() { :; }
  restart_after_leave() { :; }
  perform_local_rollback_cleanup
  [[ "$(cat "$EVENTS")" == preserve-cache=1 ]]
  # Once local configuration began, stop services, then restore original state.
  touch "$MD_BACKUP_DIR/local-configuration-started"
  : > "$EVENTS"
  perform_local_rollback_cleanup
  grep -Fxq 'preserve-cache=0' "$EVENTS"
  grep -Fxq 'enable salt-minion.service' "$EVENTS"
  grep -Fxq 'restart salt-minion.service' "$EVENTS"
  printf 'sssd.service|disabled|inactive\n' > "$MD_BACKUP_DIR/domain-services.state"
  : > "$EVENTS"
  restore_domain_service_state
  grep -Fxq 'disable sssd.service' "$EVENTS"
  grep -Fxq 'stop sssd.service' "$EVENTS"
  SERVICE_FAILURE=1
  ! restore_domain_service_state
)

(
  . "$ROOT_DIR/linux/.join-to-domain/lib/configure/leave.sh"
  MD_BACKUP_DIR="$TMP_ROOT/trust-backup"
  MD_MANIFEST="$TMP_ROOT/trust-manifest"
  LOG_FILE="$TMP_ROOT/trust-log"
  mkdir -p "$MD_BACKUP_DIR"
  : > "$MD_MANIFEST"
  restore_authselect_state() { :; }
  restore_networkmanager_dns_state() { :; }
  restore_sssd_socket_state() { :; }
  MD_NM_DNS_STATE="$TMP_ROOT/nm-state"
  is_altlinux() { return 1; }
  have_cmd() { [[ "$1" == update-ca-certificates ]]; }
  update-ca-certificates() { return 1; }
  ! restore_backups
  have_cmd() { [[ "$1" == update-ca-trust ]]; }
  update-ca-trust() { return 1; }
  ! restore_backups
)

(
  . "$ROOT_DIR/linux/.join-to-domain/lib/configure/leave.sh"
  MD_STATE_DIR="$TMP_ROOT/cache-state"
  MD_JOIN_ENV="$MD_STATE_DIR/join.env"
  MD_ROLLBACK_MARKER="$MD_STATE_DIR/rollback-in-progress"
  mkdir -p "$MD_STATE_DIR"
  touch "$MD_ROLLBACK_MARKER"
  md_backup_exists() { return 0; }
  log() { :; }
  find() { :; }
  rm() { printf '%s\n' "$*" >> "$TMP_ROOT/cache-removals"; }
  MD_PRESERVE_SSSD_CACHE=1 cleanup_domain_state
  [[ ! -f "$TMP_ROOT/cache-removals" ]]
  MD_PRESERVE_SSSD_CACHE=0 cleanup_domain_state
  grep -Fq '/var/lib/sss/db/' "$TMP_ROOT/cache-removals"
)
printf 'Rollback services, cache ownership and trust failure tests passed\n'
