#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TMP_ROOT"' EXIT
# shellcheck source=/dev/null
. "$ROOT_DIR/linux/.join-to-domain/lib/configure/service_info.sh"
log() { printf '%s\n' "$*" >> "$TMP_ROOT/log"; }
timeout() { shift; "$@"; }
SCENARIO=success
dig() {
  printf '%s\n' "$*" >> "$TMP_ROOT/calls"
  local protocol=UDP count status=NOERROR zone=md.loc. section=ANSWER flags='qr aa rd' latency=7
  [[ " $* " != *' +tcp '* ]] || protocol=TCP
  count="$(wc -l < "$TMP_ROOT/calls")"
  case "$SCENARIO" in
    NXDOMAIN|REFUSED|SERVFAIL) status="$SCENARIO"; section=AUTHORITY ;;
    timeout) printf ';; communications error: timed out\n'; return 9 ;;
    network) printf ';; communications error: end of file\n'; return 9 ;;
    dig-error) return 1 ;;
    malformed) printf 'invalid output\n'; return 0 ;;
    no-soa) section=NONE ;;
    authority) section=AUTHORITY ;;
    wrong-zone) zone=loc. ;;
    no-stats) latency="" ;;
    recursive) flags='qr rd ra' ;;
    tcp-only) if [[ "$protocol" == UDP ]]; then printf ';; timed out\n'; return 9; fi ;;
    truncated) if [[ "$protocol" == UDP ]]; then flags='qr tc rd'; section=NONE; fi ;;
    recover) if (( count <= 2 )); then status=SERVFAIL; section=NONE; fi ;;
  esac
  printf ';; ->>HEADER<<- opcode: QUERY, status: %s, id: 1\n;; flags: %s; QUERY: 1\n' "$status" "$flags"
  if [[ "$section" != NONE ]]; then
    printf ';; %s SECTION:\n%s 300 IN SOA dc.md.loc. root.md.loc. 1 2 3 4 5\n' "$section" "$zone"
  fi
  [[ -z "$latency" ]] || printf ';; Query time: %s msec\n' "$latency"
  return 0
}
run_probe() {
  : > "$TMP_ROOT/calls"
  : > "$TMP_ROOT/log"
  probe_service_dns 192.0.2.1 md.loc > "$TMP_ROOT/result"
}
for SCENARIO in success recursive no-stats truncated recover; do
  run_probe
  grep -Eq '^[0-9]+ 192.0.2.1$' "$TMP_ROOT/result"
  grep -q 'result=success' "$TMP_ROOT/log"
  case "$SCENARIO" in
    truncated) [[ "$(wc -l < "$TMP_ROOT/calls")" == 2 ]] ;;
    recover) [[ "$(wc -l < "$TMP_ROOT/calls")" == 3 ]] ;;
    *) [[ "$(wc -l < "$TMP_ROOT/calls")" == 1 ]] ;;
  esac
  grep -q -- '-r @192.0.2.1 md.loc. IN SOA -p 53' "$TMP_ROOT/calls"
  grep -q '+nomultiline +class +ttlid' "$TMP_ROOT/calls"
done
for SCENARIO in NXDOMAIN REFUSED SERVFAIL timeout network dig-error malformed no-soa authority wrong-zone tcp-only; do
  if run_probe; then printf 'Unexpected success: %s\n' "$SCENARIO" >&2; exit 1; fi
  [[ ! -s "$TMP_ROOT/result" ]]
  grep -q 'result=failed' "$TMP_ROOT/log"
  case "$SCENARIO" in
    SERVFAIL|timeout|network|tcp-only) [[ "$(wc -l < "$TMP_ROOT/calls")" == 6 ]] ;;
    *) [[ "$(wc -l < "$TMP_ROOT/calls")" == 1 ]] ;;
  esac
  case "$SCENARIO" in
    NXDOMAIN|REFUSED|SERVFAIL) grep -q "reason=$SCENARIO" "$TMP_ROOT/log" ;;
    timeout) grep -q 'reason=TIMEOUT' "$TMP_ROOT/log" ;;
    network) grep -q 'reason=NETWORK_ERROR' "$TMP_ROOT/log" ;;
    malformed) grep -q 'reason=PARSE_ERROR' "$TMP_ROOT/log" ;;
    tcp-only) grep -q 'reason=UDP_UNAVAILABLE_TCP_SOA_OK' "$TMP_ROOT/log" ;;
    no-soa|authority|wrong-zone) grep -q 'reason=NO_SOA_IN_ANSWER' "$TMP_ROOT/log" ;;
  esac
  if [[ "$SCENARIO" == authority ]]; then
    grep -q 'response_section=AUTHORITY soa_present=true' "$TMP_ROOT/log"
  fi
done
: > "$TMP_ROOT/calls"
if probe_service_dns 192.0.2.1 md.loc "$SECONDS"; then exit 1; fi
[[ ! -s "$TMP_ROOT/calls" ]]
grep -q 'reason=discovery_deadline' "$TMP_ROOT/log"
(
  unset -f dig
  PATH="$TMP_ROOT"
  if probe_service_dns 192.0.2.1 md.loc; then exit 1; fi
)
grep -q 'reason=dig_missing' "$TMP_ROOT/log"
printf 'DNS SOA regression tests passed\n'
