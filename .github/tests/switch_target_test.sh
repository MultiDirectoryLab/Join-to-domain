#!/usr/bin/env bash
set -eu
root="$(cd "$(dirname "$0")/../.." && pwd)"
. "$root/linux/.join-to-domain/lib/configure/flow.sh"
. "$root/linux/.join-to-domain/lib/configure/state.sh"
preflight() { :; }
user_info() { :; }
ui_text() { echo "$1"; }
log() { :; }
die() { exit 12; }
recoverable_incomplete_join_detected() { return 1; }
detect_domain_state() { DETECTED_DOMAIN_STATE=managed_join; }
prepare_service_info() {
  [[ "$MD_SWITCH_PROBE" == 1 && -z "$SAVED_DOMAIN" ]] || exit 3
  [[ "$scenario" != service-failure ]] || return 1
  API_HOST=test.example
  DOMAIN=new.example
  CURL_CA_BUNDLE=test
}
read_tty() { printf -v "$1" test; }
read_secret_tty() { printf -v "$1" test; }
api_auth_cookie() { [[ "$scenario" != auth-failure ]] && echo cookie; }
api_rootdse_domain() {
  [[ "$scenario" != discovery-failure ]] || return 1
  if [[ "$scenario" == mismatch ]]; then echo other.example; else echo new.example; fi
}
openssl() { echo fingerprint; }
switch_from_existing_domain() {
  [[ "$DOMAIN" == new.example && "$access_token" == cookie ]] || exit 4
  exit 42
}
for scenario in service-failure auth-failure discovery-failure mismatch success; do
  status=0
  ( SAVED_DOMAIN=old.example; join_domain ) || status=$?
  expected=12
  [[ "$scenario" != success ]] || expected=42
  [[ "$status" == "$expected" ]] || { echo "$scenario: $status"; exit 1; }
done
echo 'Domain switch preflight checks passed'
