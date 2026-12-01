# Service discovery uses the same pinned endpoint and accepted TLS certificate
# as all subsequent API calls. The payload is data, never shell input.
probe_service_dns() {
  local server="$1" domain="$2" deadline="${3:-$((SECONDS + 30))}"
  local reply latency rc status section soa aa reason attempt protocol start elapsed remaining line udp_reason
  local -a transport=()
  if ! command -v dig >/dev/null 2>&1; then
    log "[DNS_SOA] server=${server} domain=${domain} result=failed reason=dig_missing"
    return 1
  fi
  if ! command -v timeout >/dev/null 2>&1; then
    log "[DNS_SOA] server=${server} domain=${domain} result=failed reason=timeout_command_missing"
    return 1
  fi
  # Three rounds, UDP followed by TCP only for transient failures. All workers
  # share one deadline, including later batches in a large GEO response.
  for attempt in 1 2 3; do
    for protocol in UDP TCP; do
      remaining=$((deadline - SECONDS))
      if (( remaining <= 0 )); then
        log "[DNS_SOA] server=${server} domain=${domain} result=failed reason=discovery_deadline"
        return 1
      fi
      (( remaining <= 2 )) || remaining=2
      transport=(+notcp +ignore)
      [[ "$protocol" != TCP ]] || transport=(+tcp)
      start="$(date +%s%3N)"
      rc=0
      # -r isolates parsing from ~/.digrc; force one-line, absolute IN records.
      # +ignore prevents dig from silently changing UDP into TCP on truncation.
      reply="$(LC_ALL=C timeout "${remaining}s" dig -r "@${server}" "${domain}." IN SOA \
        -p 53 +time=2 +tries=1 +nosearch +nomultiline +class +ttlid \
        +noall +comments +answer +authority +stats "${transport[@]}" 2>&1)" || rc=$?
      elapsed=$(( $(date +%s%3N) - start ))
      (( elapsed >= 0 )) || elapsed=0
      status="$(sed -n 's/.*status: \([A-Z0-9]*\),.*/\1/p' <<< "$reply" | head -n1)"
      section="$(awk -v zone="${domain}." '
        /^;; ANSWER SECTION:/ { section="ANSWER"; next }
        /^;; AUTHORITY SECTION:/ { section="AUTHORITY"; next }
        /^;; .*SECTION:/ { section="OTHER"; next }
        tolower($1)==zone && $3=="IN" && $4=="SOA" { print section; exit }
      ' <<< "$reply")"
      soa=false; [[ -z "$section" ]] || soa=true
      aa=false
      if grep -Eq '^;; flags:([^;]* )?aa([ ;])' <<< "$reply"; then aa=true; fi
      latency="$(awk '/^;; Query time:/ { print $4; exit }' <<< "$reply")"
      # Missing statistics are a presentation difference, not a DNS failure.
      [[ "$latency" =~ ^[0-9]+$ ]] || latency=$elapsed
      reason="${status:-PARSE_ERROR}"
      if (( rc == 124 )); then reason=TIMEOUT
      elif (( rc == 9 )); then
        reason=NETWORK_ERROR
        if grep -qi 'timed out' <<< "$reply"; then reason=TIMEOUT; fi
      elif (( rc != 0 )); then reason=DIG_ERROR
      elif grep -Eq '^;; flags:([^;]* )?tc([ ;])' <<< "$reply"; then reason=TRUNCATED
      elif [[ "$status" == NOERROR && "$section" == ANSWER ]]; then
        # Normal resolvers use UDP and switch to TCP on truncation. A TCP-only
        # server confirms the zone but cannot safely populate resolv.conf.
        if [[ "$protocol" == TCP && "$udp_reason" != TRUNCATED ]]; then
          log "[DNS_SOA] server=${server} port=53 domain=${domain} query_type=SOA protocol=TCP attempt=${attempt} response_status=${status} response_section=${section} soa_present=${soa} authoritative=${aa} duration_ms=${latency} dig_exit=${rc} result=failed reason=UDP_UNAVAILABLE_TCP_SOA_OK"
          continue 2
        fi
        log "[DNS_SOA] server=${server} port=53 domain=${domain} query_type=SOA protocol=${protocol} attempt=${attempt} response_status=${status} response_section=${section} soa_present=${soa} authoritative=${aa} duration_ms=${latency} dig_exit=${rc} result=success"
        printf '%s %s\n' "$latency" "$server"
        return 0
      elif [[ "$status" == NOERROR ]]; then reason=NO_SOA_IN_ANSWER
      fi
      log "[DNS_SOA] server=${server} port=53 domain=${domain} query_type=SOA protocol=${protocol} attempt=${attempt} response_status=${status:-NONE} response_section=${section:-NONE} soa_present=${soa} authoritative=${aa} duration_ms=${latency} dig_exit=${rc} result=failed reason=${reason}"
      while IFS= read -r line; do log "[DNS_SOA] server=${server} detail=${line}"; done <<< "$reply"
      [[ "$protocol" != UDP ]] || udp_reason="$reason"
      case "$reason" in
        TIMEOUT|NETWORK_ERROR|SERVFAIL|TRUNCATED) ;;
        *) return 1 ;;
      esac
    done
  done
  return 1
}

select_service_dns() {
  local domain="$1" server index=0 pid results selected deadline=$((SECONDS + 30))
  local -a pids=()
  shift
  results="$(mktemp -d "${TMPDIR:-/tmp}/md-dns-probes.XXXXXX")" || return 1
  # Batches bound both concurrent processes and DNS timeout costs for GEO.
  for server in "$@"; do
    (probe_service_dns "$server" "$domain" "$deadline" > "$results/$index") &
    pids+=("$!")
    index=$((index + 1))
    if (( ${#pids[@]} == 8 )); then
      for pid in "${pids[@]}"; do wait "$pid" || true; done
      pids=()
    fi
  done
  for pid in "${pids[@]}"; do wait "$pid" || true; done
  selected="$(cat "$results/"* | LC_ALL=C sort -n -k1,1 -k2,2 | awk 'NR <= 3 { printf "%s%s", sep, $2; sep=" " } END { print "" }')"
  rm -rf -- "$results"
  [[ -n "$selected" ]] || return 1
  printf '%s\n' "$selected"
}

domain_dns_error() {
  tty_echo "${RED:-\033[0;31m}$(ui_text 'The domain is not responding. Specify the MULTIDIRECTORY DNS server(s)' 'Домен не отвечает, укажите DNS сервер(а) MULTIDIRECTORY')${NC:-\033[0m}"
}

check_domain_srv() {
  local domain="$1" service name response result=0
  local -a resolver=()
  [[ -z "${2:-}" ]] || resolver=("@$2")
  for service in _ldap _kerberos; do
    name="${service}._tcp.${domain}."
    if response="$(dig -r "${resolver[@]}" "$name" IN SRV +time=2 +tries=1 +nosearch +noall +answer)" &&
      awk -v name="$name" 'tolower($1) == name && $3 == "IN" && $4 == "SRV" && $7 > 0 && $8 != "." && NF >= 8 { found=1 } END { exit !found }' <<< "$response"; then
      log "[DNS_SRV] name=${name} server=${2:-system} result=success"
    else
      log "[DNS_SRV] name=${name} server=${2:-system} result=failed"
      result=1
    fi
  done
  return "$result"
}

load_service_info() {
  local body errors http_code domain edition server selected parent curl_rc=0 line
  local explicit=false
  local -a servers=() soa_servers=() srv_servers=()
  [[ -z "${MD_EXPLICIT_DNS:-}" ]] || explicit=true
  log "[SERVICE_INFO] request=started api_host=${API_HOST} endpoint=${API_RESOLVED_IP:-${API_HOST}} port=443"
  body="$(mktemp "${TMPDIR:-/tmp}/md-service-info.XXXXXX")" || return 1
  errors="$(mktemp "${TMPDIR:-/tmp}/md-service-errors.XXXXXX")" || { rm -f "$body"; return 1; }
  chmod 600 "$body"
  http_code="$(curl -sS "${API_CURL_RESOLVE[@]}" \
      --connect-timeout "${API_CONNECT_TIMEOUT}" --max-time "${API_MAX_TIME}" \
      -H 'accept: application/json' "https://${API_HOST}/api/system/service_info" \
      -o "$body" -w '%{http_code}' 2>"$errors")" || curl_rc=$?
  log "[SERVICE_INFO] http_status=${http_code:-000} curl_exit=${curl_rc}"
  while IFS= read -r line; do log "[SERVICE_INFO] transport_detail=${line}"; done < "$errors"
  rm -f "$errors"
  if (( curl_rc == 0 )) && [[ "$http_code" == 404 ]]; then
    rm -f "$body"
    log '[SERVICE_INFO] result=not_found'
    return 44
  fi
  if (( curl_rc != 0 )) || [[ "$http_code" != 200 ]]; then
    rm -f "$body"
    log '[SERVICE_INFO] result=failed reason=http_request'
    warn "$(ui_text 'Could not retrieve MULTIDIRECTORY domain settings' 'Не удалось получить параметры домена от MULTIDIRECTORY')"
    return 1
  fi
  if ! jq -se --argjson explicit "$explicit" 'length == 1 and (.[0] | type == "object" and
      (.domain_ldap_name | type == "string") and
      (.md_edition == "Enterprise" or .md_edition == "Community")) and
      ($explicit or (.[0].md_dns_servers |
        type == "array" and length > 0 and all(.[]; type == "string")))' "$body" >/dev/null 2>&1; then
    rm -f "$body"
    log '[SERVICE_INFO] validation=failed reason=invalid_payload'
    warn "$(ui_text 'Invalid MULTIDIRECTORY domain settings' 'MULTIDIRECTORY вернул некорректные параметры домена')"
    return 1
  fi
  domain="$(jq -r '.domain_ldap_name | ascii_downcase' "$body")"
  edition="$(jq -r '.md_edition | ascii_downcase' "$body")"
  if (( ${#domain} > 253 )) || ! valid_join_domain "$domain" || valid_ipv4_address "$domain"; then
    rm -f "$body"
    log '[SERVICE_INFO] validation=failed reason=invalid_domain_ldap_name'
    warn "$(ui_text 'Invalid MULTIDIRECTORY domain name' 'MULTIDIRECTORY вернул некорректное имя домена')"
    return 1
  fi
  if [[ -n "${MD_EXPLICIT_DNS:-}" ]]; then
    rm -f "$body"
    selected="$MD_EXPLICIT_DNS"
  else
    mapfile -t servers < <(jq -r '.md_dns_servers | unique[]' "$body")
    rm -f "$body"
    for server in "${servers[@]}"; do
      if ! valid_ipv4_address "$server"; then
        log '[SERVICE_INFO] validation=failed reason=invalid_dns_ipv4'
        warn "$(ui_text 'Invalid MULTIDIRECTORY DNS server address' 'MULTIDIRECTORY вернул некорректный IPv4-адрес DNS-сервера')"
        return 1
      fi
    done
    log "[SERVICE_INFO] validation=ok domain=${domain} edition=${edition} dns_servers=${servers[*]}"
    if ! selected="$(select_service_dns "$domain" "${servers[@]}")"; then
      # GEO can report a controller FQDN. Verify its parent is a served zone;
      # the join flow also checks the resulting domain against RootDSE.
      parent="${domain#*.}"
      if [[ "$parent" == "$domain" ]] || ! valid_join_domain "$parent" ||
        ! selected="$(select_service_dns "$parent" "${servers[@]}")"; then
        log '[SERVICE_INFO] result=failed reason=no_dns_server_validates_zone'
        domain_dns_error
        warn "$(ui_text 'Could not validate the MULTIDIRECTORY DNS zone; none of the discovered DNS servers passed the check. See the log for details.' 'Не удалось проверить DNS-зону MULTIDIRECTORY: ни один из обнаруженных DNS-серверов не прошёл проверку. Подробности в журнале.')"
        return 1
      fi
      log "[SERVICE_INFO] reported_host=${domain} verified_zone=${parent}"
      domain="$parent"
    fi
    read -r -a soa_servers <<< "$selected"
    for server in "${soa_servers[@]}"; do
      if check_domain_srv "$domain" "$server"; then srv_servers+=("$server"); fi
    done
    if (( ${#srv_servers[@]} == 0 )); then
      domain_dns_error
      return 1
    fi
    selected="${srv_servers[*]}"
  fi
  DOMAIN="$domain"
  EDITION="$edition"
  WITH_SALT=0
  [[ "$edition" != enterprise ]] || WITH_SALT=1
  MD_DNS_SERVER="$selected"
  JOIN_TO_DOMAIN_ENV_KEYS="${JOIN_TO_DOMAIN_ENV_KEYS:-} EDITION WITH_SALT MD_DNS_SERVER "
  log "MultiDirectory service_info: domain=${DOMAIN}; edition=${EDITION}; DNS=${MD_DNS_SERVER}"
  log "[SERVICE_INFO] result=success selected_dns=${MD_DNS_SERVER}"
}

discover_controller_from_dns_servers() {
  local controller domain resolver
  local -a servers=()
  read -r -a servers <<< "$1"

  for controller in "${servers[@]}"; do
    # This public probe only selects a candidate. The normal Join path
    # verifies TLS and fetches the domain information again before login.
    domain="$(curl -kfsS --noproxy '*' --connect-timeout "$API_CONNECT_TIMEOUT" \
      --max-time "$API_MAX_TIME" "https://${controller}/api/system/service_info" 2>/dev/null |
      jq -ser 'select(length == 1) | .[0] |
        select(.md_edition == "Enterprise" or .md_edition == "Community") |
        .domain_ldap_name | strings | ascii_downcase')" || continue
    valid_join_domain "$domain" && ! valid_ipv4_address "$domain" || continue

    for resolver in "${servers[@]}"; do
      if check_domain_srv "$domain" "$resolver"; then
        log "Discovered MultiDirectory controller ${controller} using DNS for ${domain}"
        printf '%s\n' "$controller"
        return 0
      fi
    done
  done
  return 1
}

select_service_api_host() {
  local candidate="${API_HOST:-${SAVED_API_HOST:-}}" choice
  local use_candidate_as_dns=1
  [[ -n "${API_HOST:-}" || -z "${SAVED_API_HOST:-}" ]] || use_candidate_as_dns=0
  # Manual resolver recovery must not reuse an API-provided DNS override.
  local JOIN_TO_DOMAIN_ENV_KEYS="${JOIN_TO_DOMAIN_ENV_KEYS:-}"
  JOIN_TO_DOMAIN_ENV_KEYS="${JOIN_TO_DOMAIN_ENV_KEYS//MD_DNS_SERVER/}"
  while true; do
    if [[ -z "$candidate" ]]; then
      read_tty candidate "$(ui_text "Enter a MULTIDIRECTORY IPv4 address or domain${SAVED_API_HOST:+ [${SAVED_API_HOST}]}:" "Введите IPv4-адрес или домен MULTIDIRECTORY${SAVED_API_HOST:+ [${SAVED_API_HOST}]}:")" || return 1
      use_candidate_as_dns=1
      [[ -n "$candidate" ]] || use_candidate_as_dns=0
      candidate="${candidate:-${SAVED_API_HOST:-}}"
    fi
    if ! valid_api_host "$candidate"; then
      warn "$(ui_text 'Invalid server address' 'Некорректный адрес сервера')"
      candidate=""
      continue
    fi
    if pin_api_host "$candidate"; then
      API_HOST="$candidate"
      MD_EXPLICIT_DNS="${MD_BOOTSTRAP_DNS:-}"
      if [[ -z "$MD_EXPLICIT_DNS" && "$use_candidate_as_dns" == 1 ]] && valid_ipv4_address "$candidate"; then
        MD_EXPLICIT_DNS="$candidate"
      fi
      break
    fi
    domain_dns_error
    if [[ "${MD_SWITCH_PROBE:-0}" == 1 ]]; then
      use_candidate_as_dns=1
      read_tty candidate "$(ui_text 'Enter the new controller IPv4 address:' 'Введите IPv4-адрес нового контроллера:')" || return 1
      continue
    fi
    tty_echo "1. $(ui_text 'Enter another address or server IP' 'Ввести другой адрес или IP сервера')"
    tty_echo "2. $(ui_text 'Configure DNS servers' 'Настроить DNS-серверы')"
    tty_echo "3. $(ui_text 'Cancel' 'Отмена')"
    read_tty choice "$(ui_text 'Select (1/2/3) [1]:' 'Выберите (1/2/3) [1]:')" || return 1
    case "${choice:-1}" in
      1)
        use_candidate_as_dns=1
        MD_BOOTSTRAP_DNS=""
        read_tty candidate "$(ui_text 'Enter a MULTIDIRECTORY IPv4 address or domain:' 'Введите IPv4-адрес или домен MULTIDIRECTORY:')" || return 1
        ;;
      2)
        candidate=""
        MD_BOOTSTRAP_DNS=""
        prompt_configure_dns "" bootstrap || return 1
        candidate="$(discover_controller_from_dns_servers "$MD_BOOTSTRAP_DNS")" || candidate=""
        while [[ -z "$candidate" ]]; do
          read_tty candidate "$(ui_text 'Enter a MULTIDIRECTORY IPv4 address or domain:' 'Введите IPv4-адрес или домен MULTIDIRECTORY:')" || return 1
        done
        ;;
      3) return 1 ;;
      *) warn "$(ui_text 'Enter 1, 2 or 3' 'Введите 1, 2 или 3')" ;;
    esac
  done
}

discover_service_version() {
  curl -fsS "${API_CURL_RESOLVE[@]}" --connect-timeout "${API_CONNECT_TIMEOUT}" \
    --max-time "${API_MAX_TIME}" "https://${API_HOST}/api/openapi.json" 2>/dev/null |
    jq -er 'select(.info.title == "MultiDirectory") | .info.version | strings' 2>/dev/null
}

load_legacy_domain_settings() {
  local edition="${EDITION:-}" choice
  if [[ -z "$edition" ]] && env_has_key WITH_SALT; then
    case "${WITH_SALT:-}" in
      0) edition=community ;;
      1) edition=enterprise ;;
    esac
  fi
  if [[ -z "$edition" && -r "${INSTALL_ENV:-}" ]]; then
    edition="$(sed -n 's/^EDITION=//p' "$INSTALL_ENV" | tail -1)"
  fi
  while [[ "$edition" != enterprise && "$edition" != community ]]; do
    read_tty choice "$(ui_text 'Select edition: 1 Enterprise, 2 Community [1]:' 'Выберите редакцию: 1 Enterprise, 2 Community [1]:')" || return 1
    case "${choice:-1}" in
      1) edition=enterprise ;;
      2) edition=community ;;
    esac
  done
  EDITION="$edition"
  WITH_SALT=0
  [[ "$edition" != enterprise ]] || WITH_SALT=1
  SERVICE_INFO_LEGACY=1
  log "Using legacy domain discovery; edition=${EDITION}"
}

prepare_service_info() {
  local version status known=0
  SERVICE_INFO_LEGACY=0
  select_service_api_host || return 1
  install_md_server_certificate || return 1
  version="$(discover_service_version)" || version=""
  if [[ "$version" =~ ^v?([0-9]{1,8})\.([0-9]{1,8})\.([0-9]{1,8})(e-[0-9]+|-f)?$ ]]; then
    known=1
    local major=$((10#${BASH_REMATCH[1]})) minor=$((10#${BASH_REMATCH[2]})) patch=$((10#${BASH_REMATCH[3]}))
    log "MultiDirectory server version: $version"
    if (( major < 3 || (major == 3 && (minor < 3 || (minor == 3 && patch < 1))) )); then
      load_legacy_domain_settings
      return $?
    fi
  fi
  load_service_info && return 0
  status=$?
  if (( status == 44 && known == 0 )); then
    load_legacy_domain_settings
    return $?
  fi
  return 1
}
