#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TMP_ROOT"' EXIT
mkdir "$TMP_ROOT/bin"
cat > "$TMP_ROOT/bin/curl" <<'MOCK'
#!/usr/bin/env bash
printf '%s\n' "${CURL_CA_BUNDLE:-system}:$*" >> "$TEST_CALLS"
if [[ -n "${CURL_CA_BUNDLE:-}" ]]; then rc="$PIN_RC"; else rc="$SYSTEM_RC"; fi
[[ "$rc" == 0 ]] || printf '%s\n' "${MOCK_TLS_ERROR:-mock TLS failure $rc}" >&2
exit "$rc"
MOCK
chmod +x "$TMP_ROOT/bin/curl"
export PATH="$TMP_ROOT/bin:$PATH"
export TEST_CALLS="$TMP_ROOT/calls" PIN_RC=0 SYSTEM_RC=0
export CURL_CA_BUNDLE="$TMP_ROOT/server.pem"
printf 'test certificate\n' > "$CURL_CA_BUNDLE"
API_HOST=md.ru
API_RESOLVED_IP=192.168.69.110
API_CURL_RESOLVE=(--resolve md.ru:443:192.168.69.110)
API_CONNECT_TIMEOUT=5
API_MAX_TIME=10
ALT=1
is_altlinux() { [[ "$ALT" == 1 ]]; }
log() { printf '%s\n' "$*" >> "$TMP_ROOT/log"; }
warn() { printf '%s\n' "$*" >> "$TMP_ROOT/warnings"; }
die() { printf '%s\n' "$*" >&2; exit 1; }
ui_text() { printf '%s' "$1"; }
# shellcheck source=/dev/null
. "$ROOT_DIR/linux/.join-to-domain/lib/configure/trust.sh"
verify_md_server_tls
[[ "$(wc -l < "$TEST_CALLS")" == 2 ]]
grep -q -- '--cacert' "$TEST_CALLS"
SYSTEM_RC=60
verify_md_server_tls
grep -q 'API TLS verification uses the accepted' "$TMP_ROOT/warnings"
grep -q 'trust=ALT_system_store; curl_exit=60; detail=mock TLS failure 60' "$TMP_ROOT/log"
for PIN_RC in 60 6 7 28 35; do
  : > "$TEST_CALLS"
  if (verify_md_server_tls) 2>/dev/null; then exit 1; fi
  [[ "$(wc -l < "$TEST_CALLS")" == 1 ]]
done
PIN_RC=0
SYSTEM_RC=28
if (verify_md_server_tls) 2>/dev/null; then exit 1; fi
ALT=0
: > "$TEST_CALLS"
verify_md_server_tls
[[ "$(wc -l < "$TEST_CALLS")" == 1 ]]
CURL_CA_BUNDLE="$TMP_ROOT/missing.pem"
: > "$TEST_CALLS"
if (verify_md_server_tls) 2>/dev/null; then exit 1; fi
[[ ! -s "$TEST_CALLS" ]]

# Real X.509 identity checks: a DNS SAN containing the IP as text cannot
# substitute for an iPAddress SAN. Dates are checked before TOFU/store writes.
have_cmd() { command -v "$1" >/dev/null 2>&1; }
valid_ipv4_address() { [[ "$1" == 192.0.2.10 ]]; }
openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
  -subj /CN=md.example.test -addext subjectAltName=DNS:md.example.test,IP:192.0.2.10 \
  -keyout "$TMP_ROOT/key.pem" -out "$TMP_ROOT/valid.pem" >/dev/null 2>&1
openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
  -subj /CN=192.0.2.10 -addext subjectAltName=DNS:192.0.2.10 \
  -keyout "$TMP_ROOT/dns-key.pem" -out "$TMP_ROOT/dns-only.pem" >/dev/null 2>&1
API_HOST=192.0.2.10
API_RESOLVED_IP=192.0.2.10
validate_md_server_certificate "$TMP_ROOT/valid.pem"
if (validate_md_server_certificate "$TMP_ROOT/dns-only.pem") 2>"$TMP_ROOT/error"; then exit 1; fi
grep -q 'reissue the server certificate with this IP SAN' "$TMP_ROOT/error"
API_HOST=md.example.test
validate_md_server_certificate "$TMP_ROOT/valid.pem"
API_HOST=other.example.test
if (validate_md_server_certificate "$TMP_ROOT/valid.pem") 2>"$TMP_ROOT/error"; then exit 1; fi
grep -q 'not valid for DNS name' "$TMP_ROOT/error"
API_HOST=md.example.test
date() {
  if [[ "$*" == '-u +%s' ]]; then printf '%s\n' "$TEST_NOW"; else command date "$@"; fi
}
TEST_NOW=0
if (validate_md_server_certificate "$TMP_ROOT/valid.pem") 2>"$TMP_ROOT/error"; then exit 1; fi
grep -q 'not yet valid.*time synchronization' "$TMP_ROOT/error"
TEST_NOW=4102444800
if (validate_md_server_certificate "$TMP_ROOT/valid.pem") 2>"$TMP_ROOT/error"; then exit 1; fi
grep -q 'has expired' "$TMP_ROOT/error"
unset -f date
log_md_certificate_diagnostics "$TMP_ROOT/valid.pem"
for field in subject issuer serial not_before not_after sha256 san; do
  grep -q "certificate_${field}=" "$TMP_ROOT/log"
done
grep -q 'client_time_utc=' "$TMP_ROOT/log"
grep -q 'time_sync_status=' "$TMP_ROOT/log"
PIN_RC=60
export MOCK_TLS_ERROR='SSL certificate problem: certificate is not yet valid'
CURL_CA_BUNDLE="$TMP_ROOT/valid.pem"
if (verify_md_server_tls) 2>"$TMP_ROOT/error"; then exit 1; fi
grep -q 'not yet valid.*time synchronization' "$TMP_ROOT/error"
printf 'TLS trust regression tests passed\n'
