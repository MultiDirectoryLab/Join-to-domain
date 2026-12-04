#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
source "$ROOT_DIR/linux/.join-to-domain/lib/configure/identity_dns.sh"
source "$ROOT_DIR/linux/.join-to-domain/lib/configure/leave.sh"

log() { :; }
warn() { :; }
have_cmd() { [[ "$1" == netplan ]]; }
is_altlinux() { return 1; }
dns_route_iface() { [[ "$1" == 192.0.2.* ]] && printf 'eth-test\n'; }
networkmanager_dns_uuid() { printf 'unexpected NetworkManager selection\n' >&2; exit 9; }

MD_NETPLAN_DIR="$WORK/etc/netplan"
MD_MANIFEST="$WORK/manifest"
LOG_FILE="$WORK/log"
MD_BACKUP_DIR="$WORK"
overlay="$MD_NETPLAN_DIR/00-multidirectory-dns.yaml"
mkdir -p "$MD_NETPLAN_DIR"
cat > "$MD_NETPLAN_DIR/50-original.yaml" <<'YAML'
network:
  version: 2
  ethernets:
    eth-test:
      dhcp4: true
      nameservers:
        addresses: [192.0.2.53, 2001:db8::53]
YAML
chmod 600 "$MD_NETPLAN_DIR/50-original.yaml"

md_backup_once() { printf 'FILE_DNS_PATH=%s\n' "$1" >> "$MD_MANIFEST"; }
md_is_tracked() { grep -Fxq "FILE_DNS_PATH=$1" "$MD_MANIFEST"; }
restore_one() { [[ "$1" == "$overlay" ]] && rm -f -- "$1"; }
restore_authselect_state() { :; }
restore_networkmanager_dns_state() { :; }
restore_sssd_socket_state() { :; }
MD_NM_DNS_STATE="$WORK/nm"
netplan() {
  case "$1" in
    generate) printf 'id=eth-test, backend=networkd, set_name=(null)\n' ;;
    get)
      if command -v netplan >/dev/null && type -P netplan >/dev/null; then
        command netplan get --root-dir "$WORK" "$2"
      elif [[ "$2" == *.addresses ]]; then
        awk '/addresses:/ {gsub(/[][]|,/, ""); for (i=2; i<=NF; i++) print "- " $i}' "$MD_NETPLAN_DIR/"*.yaml
      else
        printf 'dhcp4: true\n'
      fi
      ;;
    apply) printf 'apply\n' >> "$WORK/events" ;;
  esac
}
check_domain_srv() {
  [[ "$1" == md.lan ]]
  [[ -n "${2:-}" || "${SYSTEM_DNS_WORKS:-0}" == 1 || -f "$overlay" ]]
}

SYSTEM_DNS_WORKS=1 md_set_resolv_first '192.0.2.96' md.lan
[[ ! -e "$overlay" && ! -e "$WORK/events" ]]

for servers in '192.0.2.96' '192.0.2.96 192.0.2.163'; do
  : > "$MD_MANIFEST"
  : > "$WORK/events"
  md_set_resolv_first "$servers" md.lan
  effective="$(netplan get ethernets.eth-test.nameservers.addresses | awk '{print $2}' | paste -sd' ' -)"
  [[ "$effective" == "$servers 192.0.2.53 2001:db8::53" ]]
  MD_RESTORE_OPERATION_ONLY=1 restore_backups
  [[ ! -e "$overlay" && "$(cat "$WORK/events")" == $'apply\napply' ]]
  [[ "$(netplan get ethernets.eth-test.nameservers.addresses | awk '{print $2}' | paste -sd' ' -)" == '192.0.2.53 2001:db8::53' ]]
done

[[ "$(ordered_dns_servers '192.0.2.96 192.0.2.163' '192.0.2.53,192.0.2.96')" == '192.0.2.96 192.0.2.163 192.0.2.53' ]]
(
  source "$ROOT_DIR/linux/.join-to-domain/lib/configure/identity_dns.sh"
  have_cmd() { [[ "$1" == nmcli ]]; }
  dns_route_iface() { printf 'eth-test\n'; }
  ui_text() { printf '%s' "$1"; }
  info() { :; }
  write_join_state_var() { printf '%s="%s"\n' "$1" "$2"; }
  printf '192.0.2.53,192.0.2.96\n' > "$WORK/nm-profile"
  nmcli() {
    case "$*" in
      '-t -f UUID,DEVICE connection show --active') printf 'uuid-test:eth-test\n' ;;
      '-g ipv4.dns connection show uuid uuid-test') cat "$WORK/nm-profile" ;;
      '-g ipv4.ignore-auto-dns connection show uuid uuid-test'|'-g ipv6.ignore-auto-dns connection show uuid uuid-test') printf 'no\n' ;;
      '-g ipv4.dns-priority connection show uuid uuid-test') printf '0\n' ;;
      '-g IP4.DNS device show eth-test') cat "$WORK/nm-profile" ;;
      'device reapply eth-test') [[ "${REAPPLY_FAILS:-0}" == 0 ]] ;;
      'connection up uuid uuid-test') : ;;
      'connection modify uuid uuid-test ipv4.dns '*)
        if [[ $# -ne 6 ]]; then
          [[ "$*" == 'connection modify uuid uuid-test ipv4.dns 192.0.2.53,192.0.2.96 ipv4.ignore-auto-dns no ipv4.dns-priority 0 ipv6.ignore-auto-dns no' ]]
        fi
        printf '%s\n' "$6" > "$WORK/nm-profile"
        ;;
      *) return 1 ;;
    esac
  }
  configure_dns_static_resolv_conf() { touch "$WORK/unexpected-fallback"; }
  configure_dns_systemd_resolved() { touch "$WORK/unexpected-fallback"; }
  REAPPLY_FAILS=1 apply_domain_dns '192.0.2.96 192.0.2.163' && exit 1
  [[ ! -e "$WORK/unexpected-fallback" ]]
  [[ "$(cat "$WORK/nm-profile")" == '192.0.2.96 192.0.2.163 192.0.2.53' ]]
  apply_domain_dns '192.0.2.96 192.0.2.163'
  restore_networkmanager_dns_state
  [[ "$(cat "$WORK/nm-profile")" == '192.0.2.53,192.0.2.96' ]]
)
(
  have_cmd() { return 1; }
  readlink() { printf '/run/systemd/resolve/stub-resolv.conf\n'; }
  apply_domain_dns() { printf 'apply\n' >> "$WORK/resolved-events"; }
  check_domain_srv() { [[ -n "${2:-}" ]] || grep -Fxq restart "$WORK/resolved-events" 2>/dev/null; }
  systemctl() {
    [[ "$*" == 'restart systemd-resolved.service' ]] || return 1
    printf 'restart\n' >> "$WORK/resolved-events"
  }
  md_set_resolv_first '192.0.2.96 192.0.2.163' md.lan
  [[ "$(cat "$WORK/resolved-events")" == $'apply\nrestart' ]]
)
(
  resolver="$WORK/resolv.conf"
  source <(sed "s|/etc/resolv.conf|$resolver|g" "$ROOT_DIR/linux/.join-to-domain/lib/configure/identity_dns.sh")
  have_cmd() { [[ "$1" == systemctl ]]; }
  networkmanager_dns_uuid() { return 1; }
  systemctl() {
    [[ "$*" == 'is-active --quiet NetworkManager.service' && "${NM_ACTIVE:-0}" == 1 ]]
  }
  configure_dns_static_resolv_conf() { [[ "$1" == 192.0.2.96 ]]; }

  printf '# Generated by NetworkManager\nnameserver 192.0.2.53\n' > "$resolver"
  apply_domain_dns 192.0.2.96 bootstrap
  if NM_ACTIVE=1 apply_domain_dns 192.0.2.96 bootstrap; then exit 1; fi
  printf '# Do not edit\n' >> "$resolver"
  if apply_domain_dns 192.0.2.96 bootstrap; then exit 1; fi
)
(
  have_cmd() { return 1; }
  readlink() { printf '/etc/resolv.conf\n'; }
  apply_domain_dns() { dns_applied=1; }
  check_domain_srv() {
    if [[ -n "${2:-}" ]]; then
      [[ "$2" == 192.0.2.96 && "${dns_applied:-0}" == 0 ]]
    else
      [[ "${dns_ready:-0}" == 1 ]]
    fi
  }
  if md_set_resolv_first '192.0.2.97' md.lan bootstrap; then exit 1; fi
  [[ "${dns_applied:-0}" == 0 ]]
  sleep() { [[ "$1" == 1 ]] && dns_ready=1; }
  md_set_resolv_first '192.0.2.96' md.lan bootstrap
  [[ "$dns_ready" == 1 ]]

  sleep() { :; }
  dns_applied=0
  dns_ready=0
  if md_set_resolv_first '192.0.2.96' md.lan bootstrap; then exit 1; fi
)
(
  DOMAIN=md.lan
  env_has_key() { [[ "$1" == MD_DNS_SERVER ]]; }
  sanitize_input() { printf '%s' "$1"; }
  validate_utf8_input() { return 0; }
  have_cmd() { return 1; }
  check_domain_srv() { [[ -n "${2:-}" || "${SYSTEM_DNS_WORKS:-1}" == 1 ]]; }
  apply_domain_dns() {
    printf '%s\n' "$1" >> "$WORK/bootstrap-events"
    SYSTEM_DNS_WORKS=1
  }

  MD_DNS_SERVER='192.0.2.96 192.0.2.163'
  prompt_configure_dns
  [[ ! -e "$WORK/bootstrap-events" ]]
  MD_EXPLICIT_DNS='192.0.2.96'
  prompt_configure_dns
  [[ ! -e "$WORK/bootstrap-events" ]]
  unset MD_EXPLICIT_DNS

  SYSTEM_DNS_WORKS=0
  md_set_resolv_first '192.0.2.96' "$DOMAIN" bootstrap
  [[ "$MD_BOOTSTRAP_DNS" == '192.0.2.96' ]]

  MD_EXPLICIT_DNS="$MD_BOOTSTRAP_DNS"
  prompt_configure_dns
  [[ "$MD_DNS_SERVER" == '192.0.2.96' ]]
  [[ "$(cat "$WORK/bootstrap-events")" == '192.0.2.96' ]]

  MD_EXPLICIT_DNS='192.0.2.163 192.0.2.96'
  prompt_configure_dns
  [[ "$MD_DNS_SERVER" == "$MD_EXPLICIT_DNS" ]]
  [[ "$(cat "$WORK/bootstrap-events")" == $'192.0.2.96\n192.0.2.163 192.0.2.96' ]]
)
printf 'DNS backend, single/GEO Netplan ordering and rollback tests passed\n'
