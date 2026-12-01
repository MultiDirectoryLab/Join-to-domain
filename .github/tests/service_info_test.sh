#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TMP_ROOT"' EXIT
# shellcheck source=/dev/null
. "$ROOT_DIR/linux/.join-to-domain/lib/configure/identity_dns.sh"
# shellcheck source=/dev/null
. "$ROOT_DIR/linux/.join-to-domain/lib/configure/state.sh"
# shellcheck source=/dev/null
. "$ROOT_DIR/linux/.join-to-domain/lib/configure/service_info.sh"
log() { printf '%s\n' "$*" >> "$TMP_ROOT/details"; }
timeout() { shift; "$@"; }
warn() { printf '%s\n' "$*" >> "$TMP_ROOT/warnings"; }
sanitize_input() { printf '%s' "$1"; }
ui_text() { printf '%s' "$1"; }
tty_echo() { printf '%b\n' "$*" >> "$TMP_ROOT/tty"; }
API_HOST=192.168.69.146
API_CONNECT_TIMEOUT=2
API_MAX_TIME=5
API_CURL_RESOLVE=(--resolve 192.168.69.146:443:192.168.69.146)
HTTP_CODE=200
CURL_RC=0
PAYLOAD='{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":["10.0.0.5","10.0.0.4","10.0.0.2","10.0.0.1","10.0.0.3","10.0.0.2"]}'
curl() {
  local body=""
  case "$*" in
    *openapi.json*)
      [[ -n "${MOCK_VERSION:-}" ]] || return 22
      printf '{"info":{"title":"MultiDirectory","version":"%s"}}' "$MOCK_VERSION"
      return 0 ;;
  esac
  printf '%s\n' "$*" > "$TMP_ROOT/curl-call"
  while (( $# )); do
    case "$1" in -o) body="$2"; shift ;; esac
    shift
  done
  printf '%s' "$PAYLOAD" > "$body"
  printf '%s' "$HTTP_CODE"
  return "$CURL_RC"
}
dig() {
  local arg ip="" zone="" latency
  for arg in "$@"; do
    case "$arg" in
      @*) ip="${arg#@}" ;;
      *.) zone="$arg" ;;
    esac
  done
  case "$zone" in
    _ldap._tcp.*|_kerberos._tcp.*)
      printf '%s %s\n' "$ip" "$zone" >> "$TMP_ROOT/srv-calls"
      [[ "$zone" != _ldap.* || "${MISSING_LDAP:-0}" == 0 ]] || return 0
      [[ "$zone" != _kerberos.* || "${MISSING_KERBEROS:-0}" == 0 ]] || return 0
      if [[ "$ip" == "${BROKEN_SRV_SERVER:-}" && "$zone" == _kerberos.* ]]; then
        printf '%s 300 IN SRV 0 0 0 .\n' "$zone"
        return 0
      fi
      printf '%s 300 IN SRV 0 0 389 dc.%s\n' "$zone" "${MOCK_ZONE:-md.ru}."
      return 0
      ;;
  esac
  printf '%s\n' "$ip" >> "$TMP_ROOT/dns-calls"
  case "$ip" in
    10.0.0.1) return 9 ;;
    10.0.0.2) latency=30 ;;
    10.0.0.3) latency=5 ;;
    10.0.0.4) latency=15 ;;
    10.0.0.5) latency=80 ;;
    *) return 9 ;;
  esac
  if [[ "$zone" == dc.geo.md.ru. ]]; then
    printf ';; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n;; AUTHORITY SECTION:\ngeo.md.ru. 300 IN SOA dc.geo.md.ru. root.geo.md.ru. 1 2 3 4 5\n'
    return 0
  fi
  [[ "$zone" == "${MOCK_ZONE:-md.ru}." ]] || return 0
  printf ';; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n;; flags: qr aa rd; QUERY: 1, ANSWER: 1\n;; ANSWER SECTION:\n%s 300 IN SOA dc.%s root.%s 1 2 3 4 5\n;; Query time: %s msec\n' "$zone" "$zone" "$zone" "$latency"
}
load_service_info
[[ "$DOMAIN" == md.ru && "$EDITION" == enterprise && "$WITH_SALT" == 1 ]]
[[ "$MD_DNS_SERVER" == '10.0.0.3 10.0.0.4 10.0.0.2' ]]
[[ "$(wc -l < "$TMP_ROOT/dns-calls")" == 10 ]]
grep -Fxq '10.0.0.3 _ldap._tcp.md.ru.' "$TMP_ROOT/srv-calls"
grep -Fxq '10.0.0.3 _kerberos._tcp.md.ru.' "$TMP_ROOT/srv-calls"
(
  MISSING_KERBEROS=1
  if load_service_info; then exit 1; fi
  grep -Fq $'\033[0;31mThe domain is not responding' "$TMP_ROOT/tty"
)
(
  MISSING_LDAP=1
  : > "$TMP_ROOT/srv-calls"
  if load_service_info; then exit 1; fi
  grep -Fxq '10.0.0.3 _kerberos._tcp.md.ru.' "$TMP_ROOT/srv-calls"
)
(
  BROKEN_SRV_SERVER=10.0.0.3
  load_service_info
  [[ "$MD_DNS_SERVER" == '10.0.0.4 10.0.0.2' ]]
)
[[ "$JOIN_TO_DOMAIN_ENV_KEYS" == *' MD_DNS_SERVER '* ]]
grep -q '/api/system/service_info' "$TMP_ROOT/curl-call"
! grep -Eq -- '(^| )(-k|--insecure)( |$)' "$TMP_ROOT/curl-call"
PAYLOAD="${PAYLOAD/Enterprise/Community}"
load_service_info
[[ "$EDITION" == community && "$WITH_SALT" == 0 ]]
(
  MOCK_ZONE=geo.md.ru
  PAYLOAD="${PAYLOAD/md.ru/DC.GEO.MD.RU}"
  load_service_info
  [[ "$DOMAIN" == geo.md.ru && "$MD_DNS_SERVER" == '10.0.0.3 10.0.0.4 10.0.0.2' ]]
  PAYLOAD="${PAYLOAD/DC.GEO.MD.RU/geo.md.ru}"
  load_service_info
  [[ "$DOMAIN" == geo.md.ru ]]
)
for PAYLOAD in \
  'invalid json' \
  '{}' \
  '{"domain_ldap_name":"md.ru","md_edition":"Unknown","md_dns_servers":["10.0.0.2"]}' \
  '{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":[]}' \
  '{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":[null]}' \
  '{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":["999.0.0.1"]}' \
  '{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":["10.0.0.1"]}' \
  '{"domain_ldap_name":"$(touch /tmp/never)","md_edition":"Enterprise","md_dns_servers":["10.0.0.2"]}' \
  '{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":["10.0.0.2"]} {}'; do
  DOMAIN=preserved.example
  EDITION=preserved-edition
  WITH_SALT=preserved-salt
  MD_DNS_SERVER=preserved-dns
  JOIN_TO_DOMAIN_ENV_KEYS=' PRESERVED_KEY '
  if load_service_info; then printf 'Accepted invalid service_info: %s\n' "$PAYLOAD" >&2; exit 1; fi
  [[ "$DOMAIN" == preserved.example && "$EDITION" == preserved-edition ]]
  [[ "$WITH_SALT" == preserved-salt && "$MD_DNS_SERVER" == preserved-dns ]]
  [[ "$JOIN_TO_DOMAIN_ENV_KEYS" == ' PRESERVED_KEY ' ]]
done
PAYLOAD='{"domain_ldap_name":"md.ru","md_edition":"Enterprise","md_dns_servers":["10.0.0.2"]}'
HTTP_CODE=503
if load_service_info; then exit 1; fi
HTTP_CODE=200
CURL_RC=28
if load_service_info; then exit 1; fi
CURL_RC=0
# An unresolved name must allow bootstrap by IP, before DNS is configured.
pin_api_host() {
  printf '%s\n' "$1" >> "$TMP_ROOT/pin-calls"
  [[ "$1" == 192.168.69.146 ]]
}
install_md_server_certificate() { :; }
read_tty() {
  if [[ "$1" == choice ]]; then printf -v "$1" '%s' 1; else printf -v "$1" '%s' 192.168.69.146; fi
}
API_HOST=does-not-resolve.example
: > "$TMP_ROOT/tty"
prepare_service_info
grep -Fq $'\033[0;31mThe domain is not responding' "$TMP_ROOT/tty"
[[ "$API_HOST" == 192.168.69.146 && "$DOMAIN" == md.ru && "$MD_DNS_SERVER" == 192.168.69.146 ]]
[[ "$(paste -sd, "$TMP_ROOT/pin-calls")" == does-not-resolve.example,192.168.69.146 ]]
# Saved host is also only a bootstrap hint: an obsolete DNS record can be
# recovered by entering its IP without changing the LDAP domain identity.
: > "$TMP_ROOT/pin-calls"
unset API_HOST
SAVED_API_HOST=old-saved.example
prepare_service_info
[[ "$API_HOST" == 192.168.69.146 && "$DOMAIN" == md.ru && "$MD_DNS_SERVER" == 192.168.69.146 ]]
[[ "$(paste -sd, "$TMP_ROOT/pin-calls")" == old-saved.example,192.168.69.146 ]]
# An explicit IP takes priority over a saved name and asks no DNS fallback.
: > "$TMP_ROOT/pin-calls"
API_HOST=192.168.69.146
read_tty() { printf 'Unexpected prompt for an explicit IP\n' >&2; return 1; }
prepare_service_info
[[ "$(cat "$TMP_ROOT/pin-calls")" == 192.168.69.146 ]]
# A resolvable domain name uses the same canonical SRV queries as an IPv4 bootstrap.
(
  API_HOST=md.ru
  pin_api_host() { [[ "$1" == md.ru ]]; }
  : > "$TMP_ROOT/srv-calls"
  prepare_service_info
  grep -Fxq '10.0.0.2 _ldap._tcp.md.ru.' "$TMP_ROOT/srv-calls"
  grep -Fxq '10.0.0.2 _kerberos._tcp.md.ru.' "$TMP_ROOT/srv-calls"
)
# A DNS prompt for a known domain still validates both SRV records.
(
  YELLOW= NC=
  attempt=0
  env_has_key() { return 1; }
  validate_utf8_input() { return 0; }
  read_tty() {
    if [[ "$1" == choice ]]; then
      printf 'Unexpected DNS confirmation\n' >&2
      return 1
    else
      attempt=$((attempt + 1))
      case "$attempt" in
        1) printf -v "$1" '%s' '10.0.0.1,10.0.0.2' ;;
        2) printf -v "$1" '%s' 10.0.0.2 ;;
        *) return 1 ;;
      esac
    fi
  }
  check_domain_srv() {
    printf 'srv %s %s\n' "$1" "${2:-system}" >> "$TMP_ROOT/manual-dns"
    [[ "${2:-}" == 10.0.0.2 ]]
  }
  md_set_resolv_first() { printf 'apply %s\n' "$1" >> "$TMP_ROOT/manual-dns"; }
  : > "$TMP_ROOT/tty"
  prompt_configure_dns MD.RU
  [[ "$(cat "$TMP_ROOT/manual-dns")" == $'srv md.ru 10.0.0.1\nsrv md.ru 10.0.0.2\nsrv md.ru 10.0.0.2\napply 10.0.0.2' ]]
  grep -Fq $'\033[0;31mThe domain is not responding' "$TMP_ROOT/tty"
)
(
  DOMAIN=stale.example
  MD_EXPLICIT_DNS=10.0.0.99
  env_has_key() { return 1; }
  validate_utf8_input() { return 0; }
  read_tty() {
    [[ "$1" == dns_input ]] || exit 90
    printf -v "$1" '%s' '10.0.0.1,10.0.0.2'
  }
  check_domain_srv() { exit 91; }
  md_set_resolv_first() {
    [[ "$1" == '10.0.0.1 10.0.0.2' && -z "$2" && "$3" == bootstrap ]] || exit 92
    MD_BOOTSTRAP_DNS="$1"
  }
  prompt_configure_dns "" bootstrap
  [[ "$MD_BOOTSTRAP_DNS" == '10.0.0.1 10.0.0.2' ]]
)
(
  API_HOST=unresolved.example
  DOMAIN=stale.example
  API_CONNECT_TIMEOUT=2
  API_MAX_TIME=4
  pin_api_host() { [[ "$1" == 10.0.0.2 ]]; }
  read_tty() {
    [[ "$1" == choice ]] || exit 93
    printf -v "$1" '%s' 2
  }
  prompt_configure_dns() { MD_BOOTSTRAP_DNS='10.0.0.1 10.0.0.2'; }
  curl() {
    case "${*: -1}" in
      https://10.0.0.1/*) return 7 ;;
      https://10.0.0.2/*) printf '%s' '{"domain_ldap_name":"new.example","md_edition":"Enterprise"}' ;;
      *) return 1 ;;
    esac
  }
  check_domain_srv() {
    printf '%s %s\n' "$1" "$2" >> "$TMP_ROOT/bootstrap-srv"
    [[ "$1 $2" == 'new.example 10.0.0.2' ]]
  }
  select_service_api_host
  [[ "$API_HOST" == 10.0.0.2 && "$DOMAIN" == stale.example ]]
  [[ "$MD_EXPLICIT_DNS" == '10.0.0.1 10.0.0.2' ]]
  [[ "$(cat "$TMP_ROOT/bootstrap-srv")" == $'new.example 10.0.0.1\nnew.example 10.0.0.2' ]]
)
API_HOST=unresolved.example
DNS_FIXED=0
JOIN_TO_DOMAIN_ENV_KEYS=' EDITION MD_DNS_SERVER '
pin_api_host() {
  printf '%s\n' "$1" >> "$TMP_ROOT/pinned-hosts"
  [[ "$DNS_FIXED" == 1 && "$1" == new.example ]]
}
read_tty() {
  case "$1" in
    choice) printf -v "$1" '%s' 2 ;;
    candidate) printf -v "$1" '%s' new.example ;;
    *) return 1 ;;
  esac
}
prompt_configure_dns() {
  [[ -z "$1" && "$2" == bootstrap ]]
  [[ "$JOIN_TO_DOMAIN_ENV_KEYS" != *MD_DNS_SERVER* ]]
  DNS_FIXED=1
  MD_BOOTSTRAP_DNS='10.0.0.1 10.0.0.2'
}
discover_controller_from_dns_servers() { return 1; }
select_service_api_host
[[ "$API_HOST" == new.example && "$DNS_FIXED" == 1 ]]
[[ "$MD_EXPLICIT_DNS" == '10.0.0.1 10.0.0.2' ]]
[[ "$(cat "$TMP_ROOT/pinned-hosts")" == $'unresolved.example\nnew.example' ]]
[[ "$JOIN_TO_DOMAIN_ENV_KEYS" == ' EDITION MD_DNS_SERVER ' ]]
unset MD_BOOTSTRAP_DNS
# Explicit DNS order is independent of the API DNS field.
(
  MD_EXPLICIT_DNS='10.0.0.9 10.0.0.8'
  PAYLOAD='{"domain_ldap_name":"md.ru","md_edition":"Enterprise"}'
  select_service_dns() { return 99; }
  load_service_info
  [[ "$MD_DNS_SERVER" == '10.0.0.9 10.0.0.8' ]]
)
# Cancel does not reach certificate installation or another API request.
pin_api_host() { return 1; }
read_tty() { printf -v "$1" '%s' 3; }
install_md_server_certificate() { touch "$TMP_ROOT/unexpected-certificate-install"; }
if prepare_service_info; then exit 1; fi
[[ ! -e "$TMP_ROOT/unexpected-certificate-install" ]]
# Exercise the selector with a pinned controller and inspect actual service requests.
pin_api_host() { return 0; }
install_md_server_certificate() { :; }
API_HOST=192.168.69.146
while read -r MOCK_VERSION HTTP_CODE outcome request; do
  [[ "$MOCK_VERSION" != unknown ]] || MOCK_VERSION=""
  rm -f "$TMP_ROOT/curl-call"
  DOMAIN=""
  EDITION=enterprise
  WITH_SALT=""
  actual=failure
  if prepare_service_info; then
    actual=service
    if [[ -z "$DOMAIN" ]]; then actual=legacy; fi
    [[ "$EDITION" == enterprise && "$WITH_SALT" == 1 ]]
  fi
  [[ "$actual" == "$outcome" ]] || { echo "version=$MOCK_VERSION http=$HTTP_CODE expected=$outcome actual=$actual" >&2; exit 1; }
  if [[ "$request" == yes ]]; then [[ -f "$TMP_ROOT/curl-call" ]]; else [[ ! -f "$TMP_ROOT/curl-call" ]]; fi
done <<'CASES'
3.3.0 503 legacy no
3.3.1 200 service yes
3.10.0 200 service yes
3.3.1 404 failure yes
unknown 404 legacy yes
unknown 200 service yes
unknown 403 failure yes
unknown 503 failure yes
CASES
printf 'Service info regression tests passed\n'
