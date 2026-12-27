log_md_certificate_diagnostics() {
  local certificate="$1" source="${2:-received}" field value sync_status

  log "[TLS_CERT] source=${source}; host=${API_HOST}; endpoint=${API_RESOLVED_IP:-${API_HOST}}:443"
  for field in subject issuer serial startdate enddate fingerprint; do
    value="$(LC_ALL=C openssl x509 -in "$certificate" -noout "-$field" -sha256 2>/dev/null)" || value=unavailable
    case "$field" in
      startdate) field=not_before ;;
      enddate) field=not_after ;;
      fingerprint) field=sha256 ;;
    esac
    log "[TLS_CERT] certificate_${field}=${value#*=}"
  done
  value="$(LC_ALL=C openssl x509 -in "$certificate" -noout -ext subjectAltName 2>/dev/null)" || value=unavailable
  log "[TLS_CERT] certificate_san=${value//$'\n'/ }"
  log "[TLS_CERT] client_time_utc=$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  sync_status=unavailable
  if have_cmd timedatectl; then
    sync_status="$(LC_ALL=C timedatectl show -p NTPSynchronized -p NTP -p TimeUSec 2>/dev/null)" || sync_status=unavailable
  fi
  log "[TLS_CERT] time_sync_status=${sync_status//$'\n'/;}"
}

validate_md_server_certificate() {
  local certificate="$1" not_before not_after now identity

  # OpenSSL 3.0 can return success for an identity mismatch.
  if valid_ipv4_address "${API_HOST}"; then
    identity=$(LC_ALL=C openssl x509 -in "$certificate" -noout -checkip "${API_HOST}" 2>/dev/null) &&
      [[ "$identity" == "IP ${API_HOST} does match certificate" ]] \
      || die "$(ui_text "MULTIDIRECTORY certificate is not valid for IP ${API_HOST}. Use a matching FQDN or reissue the server certificate with this IP SAN" "Сертификат MULTIDIRECTORY не подходит для IP ${API_HOST}. Используйте корректный FQDN или перевыпустите сертификат сервера с этим IP SAN")"
  else
    identity=$(LC_ALL=C openssl x509 -in "$certificate" -noout -checkhost "${API_HOST}" 2>/dev/null) &&
      [[ "$identity" == "Hostname ${API_HOST} does match certificate" ]] \
      || die "$(ui_text "MULTIDIRECTORY certificate is not valid for DNS name ${API_HOST}; check the server certificate SAN" "Сертификат MULTIDIRECTORY не подходит для DNS-имени ${API_HOST}; проверьте SAN сертификата сервера")"
  fi

  not_before="$(LC_ALL=C openssl x509 -in "$certificate" -noout -startdate)" \
    && not_before="$(LC_ALL=C date -u -d "${not_before#*=}" +%s)" \
    || die "Unable to read MULTIDIRECTORY certificate notBefore"
  not_after="$(LC_ALL=C openssl x509 -in "$certificate" -noout -enddate)" \
    && not_after="$(LC_ALL=C date -u -d "${not_after#*=}" +%s)" \
    || die "Unable to read MULTIDIRECTORY certificate notAfter"
  now="$(date -u +%s)"
  if (( now < not_before )); then
    log "[TLS_CERT] validity=not_yet_valid; client_epoch=${now}; not_before_epoch=${not_before}"
    die "$(ui_text "MULTIDIRECTORY certificate is not yet valid. Check certificate dates and client/server time synchronization" "Сертификат MULTIDIRECTORY ещё не вступил в силу. Проверьте даты сертификата и синхронизацию времени клиента и сервера")"
  elif (( now > not_after )); then
    log "[TLS_CERT] validity=expired; client_epoch=${now}; not_after_epoch=${not_after}"
    die "$(ui_text "MULTIDIRECTORY certificate has expired. Check certificate dates and time synchronization" "Срок действия сертификата MULTIDIRECTORY истёк. Проверьте даты сертификата и синхронизацию времени")"
  fi
  log "[TLS_CERT] identity=ok; validity=ok"
}

refresh_md_trust_store() {
  if is_altlinux; then
    have_cmd update-ca-trust || return 1
    update-ca-trust extract
  elif have_cmd update-ca-certificates; then
    update-ca-certificates
  elif have_cmd update-ca-trust; then
    update-ca-trust extract
  else
    return 1
  fi
}

verify_md_server_tls() {
  local tls_error tls_rc
  [[ -n "${CURL_CA_BUNDLE:-}" && -s "$CURL_CA_BUNDLE" ]] \
    || die "TLS verification failed: MULTIDIRECTORY certificate bundle is missing"
  tls_error="$(mktemp)"
  # The accepted certificate is the trust source for every API request.
  # Validate it first; a system-store diagnostic must never bypass this check.
  if LC_ALL=C curl -sS "${API_CURL_RESOLVE[@]}" --cacert "$CURL_CA_BUNDLE" \
      --connect-timeout "${API_CONNECT_TIMEOUT}" --max-time "${API_MAX_TIME}" \
      "https://${API_HOST}/" -o /dev/null 2>"$tls_error"; then
    log "TLS verification: host=${API_HOST}; endpoint=${API_RESOLVED_IP:-${API_HOST}}; trust=accepted_certificate; status=ok"
  else
    tls_rc=$?
    log "TLS verification: host=${API_HOST}; endpoint=${API_RESOLVED_IP:-${API_HOST}}; trust=accepted_certificate; curl_exit=${tls_rc}; detail=$(cat "$tls_error")"
    if [[ "$tls_rc" -eq 60 ]] && LC_ALL=C grep -qi 'certificate is not yet valid' "$tls_error"; then
      rm -f "$tls_error"
      die "$(ui_text "MULTIDIRECTORY certificate is not yet valid. Check certificate dates and client/server time synchronization" "Сертификат MULTIDIRECTORY ещё не вступил в силу. Проверьте даты сертификата и синхронизацию времени клиента и сервера")"
    fi
    rm -f "$tls_error"
    die "$(ui_text "TLS verification failed with the accepted MULTIDIRECTORY certificate (curl ${tls_rc})" "Проверка TLS по принятому сертификату MULTIDIRECTORY не пройдена (curl ${tls_rc})")"
  fi
  # ALT's generated bundle can omit a self-signed server certificate without
  # CA constraints. API calls still verify TLS using CURL_CA_BUNDLE above.
  if is_altlinux; then
    if env -u CURL_CA_BUNDLE -u SSL_CERT_FILE -u SSL_CERT_DIR curl -sS \
      "${API_CURL_RESOLVE[@]}" --connect-timeout "${API_CONNECT_TIMEOUT}" \
      --max-time "${API_MAX_TIME}" "https://${API_HOST}/" -o /dev/null 2>"$tls_error"; then
      log "TLS verification: host=${API_HOST}; trust=ALT_system_store; status=ok"
    else
      tls_rc=$?
      log "TLS verification: host=${API_HOST}; trust=ALT_system_store; curl_exit=${tls_rc}; detail=$(cat "$tls_error")"
      rm -f "$tls_error"
      if [[ "$tls_rc" -eq 60 ]]; then
        warn "$(ui_text "ALT system trust store does not validate this certificate; API TLS verification uses the accepted MULTIDIRECTORY certificate" "Системное хранилище ALT не подтверждает сертификат; TLS запросов API проверяется по принятому сертификату MULTIDIRECTORY")"
        return 0
      fi
      die "$(ui_text "TLS system trust check failed (curl ${tls_rc}); see the log for transport details" "Проверка TLS через системное хранилище завершилась ошибкой (curl ${tls_rc}); подробности подключения в журнале")"
    fi
  fi
  rm -f "$tls_error"
}

install_md_server_certificate() {
  local tmp_cert
  local tmp_trusted
  local tls_error
  local fingerprint
  local trust_file

  need_cmd openssl
  need_cmd timeout
  tmp_cert="$(mktemp)"
  tmp_trusted="$(mktemp)"
  tls_error="$(mktemp)"
  trap 'rm -f "${tmp_cert:-}" "${tmp_trusted:-}" "${tls_error:-}"; trap - RETURN' RETURN

  log "Retrieving TLS certificate from ${API_HOST}:443"
  if ! timeout "${API_MAX_TIME}" openssl s_client \
      -connect "${API_RESOLVED_IP:-${API_HOST}}:443" \
      -servername "${API_HOST}" \
      -showcerts </dev/null 2>"$tls_error" \
      | openssl x509 -outform PEM >"${tmp_cert}" 2>>"$tls_error"; then
    log "[TLS_CERT] retrieval=failed; endpoint=${API_RESOLVED_IP:-${API_HOST}}:443; detail=$(cat "$tls_error")"
    die "Failed to retrieve TLS certificate from ${API_HOST}:443"
  fi

  # Inspect identity and validity before changing the trust store or accepting
  # TOFU. A matching fingerprint never overrides hostname/date verification.
  log_md_certificate_diagnostics "$tmp_cert"
  validate_md_server_certificate "$tmp_cert"

  fingerprint="$(openssl x509 -in "${tmp_cert}" -noout -fingerprint -sha256 | sed 's/^.*=//')"

  if is_altlinux; then
    have_cmd update-ca-trust || die "ALT update-ca-trust is unavailable"
    trust_file="/etc/pki/ca-trust/source/anchors/multidirectory-${API_HOST}.crt"
  elif [[ -d /usr/local/share/ca-certificates ]] && have_cmd update-ca-certificates; then
    trust_file="/usr/local/share/ca-certificates/multidirectory-${API_HOST}.crt"
  elif have_cmd update-ca-trust; then
    trust_file="/etc/pki/ca-trust/source/anchors/multidirectory-${API_HOST}.crt"
  else
    die "Unsupported system CA trust store"
  fi

  if [[ -f "$trust_file" ]] && \
      [[ "$(openssl x509 -in "$trust_file" -noout -fingerprint -sha256 2>/dev/null | sed 's/^.*=//')" == "$fingerprint" ]]; then
    if [[ "${MD_SWITCH_PROBE:-0}" != 1 ]] && is_altlinux && grep -q '^-----BEGIN TRUSTED CERTIFICATE-----' "$trust_file"; then
      # Migrate an anchor installed by an earlier generic RPM implementation.
      # The fingerprint is unchanged; this is a format repair, not a new TOFU.
      md_backup_once "$trust_file"
      install -m 0644 "$tmp_cert" "$trust_file"
      md_track "$trust_file"
    fi
    CURL_CA_BUNDLE="$trust_file"
    export CURL_CA_BUNDLE
    if [[ "${MD_SWITCH_PROBE:-0}" != 1 ]] && is_altlinux; then
      refresh_md_trust_store >> "$LOG_FILE" 2>&1 || die "Failed to update ALT system trust store"
    fi
    verify_md_server_tls
    log "Reusing installed MultiDirectory certificate: ${trust_file}"
    return 0
  fi

  if [[ -f "$trust_file" ]]; then
    local installed_fingerprint choice
    log_md_certificate_diagnostics "$trust_file" installed
    installed_fingerprint="$(openssl x509 -in "$trust_file" -noout -fingerprint -sha256 2>/dev/null | sed 's/^.*=//')"
    warn "$(ui_text "The MULTIDIRECTORY server certificate has changed" "Сертификат сервера MULTIDIRECTORY изменился")"
    tty_echo "$(ui_text "Installed SHA-256: ${installed_fingerprint:-unknown}" "Установленный SHA-256: ${installed_fingerprint:-неизвестен}")"
    tty_echo "$(ui_text "Received SHA-256: ${fingerprint}" "Полученный SHA-256: ${fingerprint}")"
    read_tty choice "$(ui_text "Trust the changed certificate? (1 - yes, 2 - cancel):" "Доверять изменённому сертификату? (1 — да, 2 — отмена):")"
    [[ "$choice" == 1 ]] || die "Changed MULTIDIRECTORY certificate was not accepted"
  fi

  warn "$(ui_text "Trusting certificate received on first connection (TOFU), SHA-256: ${fingerprint}" "Устанавливается доверие сертификату, полученному при первом подключении (TOFU), SHA-256: ${fingerprint}")"

  if [[ "${MD_SWITCH_PROBE:-0}" == 1 || -z "${MD_BACKUP_DIR:-}" || ! -f "${MD_MANIFEST:-}" ]]; then
    MD_EPHEMERAL_CA_BUNDLE="$(mktemp "${TMPDIR:-/tmp}/md-rejoin-ca.XXXXXX.pem")"
    install -m 0600 "$tmp_cert" "$MD_EPHEMERAL_CA_BUNDLE"
    CURL_CA_BUNDLE="$MD_EPHEMERAL_CA_BUNDLE"
    export CURL_CA_BUNDLE MD_EPHEMERAL_CA_BUNDLE
    trap 'rm -f "${MD_EPHEMERAL_CA_BUNDLE:-}"' EXIT
    verify_md_server_tls
    log "Using temporary certificate trust for controller verification"
    return 0
  fi

  if is_altlinux; then
    # GnuTLS on ALT needs a plain PEM anchor, without OpenSSL AUX trust data.
    install -d -m 0755 "$(dirname -- "$trust_file")"
    md_backup_once "$trust_file"
    install -m 0644 "$tmp_cert" "$trust_file"
    md_track "$trust_file"
    refresh_md_trust_store >> "$LOG_FILE" 2>&1 || die "Failed to update ALT system trust store"
  elif [[ -d /usr/local/share/ca-certificates ]] && have_cmd update-ca-certificates; then
    md_backup_once "${trust_file}"
    install -m 0644 "${tmp_cert}" "${trust_file}"
    md_track "${trust_file}"
    update-ca-certificates >> "$LOG_FILE" 2>&1
  elif have_cmd update-ca-trust; then
    # RHEL's shared trust store may ignore a legacy self-signed server
    # certificate that has no Basic Constraints extension.  Store it as an
    # OpenSSL TRUSTED CERTIFICATE with an explicit TLS server trust purpose so
    # update-ca-trust includes it in the generated CA bundle.
    install -d -m 0755 "$(dirname -- "${trust_file}")"
    md_backup_once "${trust_file}"
    openssl x509 \
      -in "${tmp_cert}" \
      -addtrust serverAuth \
      -trustout \
      -out "${tmp_trusted}" \
      || die "Failed to mark the MULTIDIRECTORY certificate as trusted for TLS"
    install -m 0644 "${tmp_trusted}" "${trust_file}"
    md_track "${trust_file}"
    update-ca-trust extract >> "$LOG_FILE" 2>&1
  else
    die "Unsupported system CA trust store"
  fi

  # Some RHEL-like distributions generate their system trust bundle in a
  # location different from the CA file used by curl.  Keep every API request
  # in this join process pinned to the certificate that was just verified and
  # installed instead of relying on curl's compile-time CA bundle path.
  CURL_CA_BUNDLE="${trust_file}"
  export CURL_CA_BUNDLE

  verify_md_server_tls

  log "MultiDirectory TLS certificate installed: ${trust_file}"
}

renew_md_server_certificate() {
  need_root
  setup_logging
  load_os_release
  md_init_state
  load_join_state
  load_active_backup || die "Active join backup is missing or corrupted"
  API_HOST="${SAVED_API_HOST:-}"

  while [[ -z "${API_HOST}" ]]; do
    read_tty API_HOST "$(ui_text "Enter MULTIDIRECTORY server address (IPv4 or FQDN):" "Введите адрес сервера MULTIDIRECTORY (IPv4 или FQDN):")"
    API_HOST="$(sanitize_input "${API_HOST}")"

    if [[ -z "${API_HOST}" ]]; then
      warn "$(ui_text "Server address cannot be empty" "Адрес сервера не может быть пустым")"
      continue
    fi

    if ! valid_api_host "${API_HOST}"; then
      warn "$(ui_text "Invalid server address: ${API_HOST}" "Некорректный адрес сервера: ${API_HOST}")"
      API_HOST=""
    fi
  done

  log "Checking API host address: ${API_HOST}"
  api_host_resolution_ok "${API_HOST}" || die "DNS resolution failed: ${API_HOST}"
  pin_api_host "${API_HOST}" \
    || die "Failed to resolve an IPv4 address for API host ${API_HOST}"

  activity_start "$(ui_text "Renewing the MULTIDIRECTORY certificate" "Обновление сертификата MULTIDIRECTORY")"
  install_md_server_certificate
  activity_stop
  log "MultiDirectory TLS certificate renewed successfully"
  user_ok "$(ui_text "MULTIDIRECTORY TLS certificate renewed successfully" "TLS-сертификат MULTIDIRECTORY успешно обновлён")"
}
