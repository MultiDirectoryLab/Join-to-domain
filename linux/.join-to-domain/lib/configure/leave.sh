load_join_env() {
  load_join_state

  DOMAIN="${SAVED_DOMAIN:-}"
  REALM="${SAVED_REALM:-}"
  LDAP_BASE_DN="${SAVED_LDAP_BASE_DN:-}"
  LDAP_COMPUTER_OU="${SAVED_LDAP_COMPUTER_OU:-}"
  HOSTNAME="${SAVED_HOSTNAME:-}"
  FQDN="${SAVED_FQDN:-}"
  API_HOST="${SAVED_API_HOST:-}"
  WITH_SALT="${SAVED_WITH_SALT:-0}"
  EDITION="${SAVED_EDITION:-community}"
  SALT_MASTER="${SAVED_SALT_MASTER:-}"
  SALT_MINION_ID="${SAVED_SALT_MINION_ID:-}"
  COMPUTER_DN="${SAVED_COMPUTER_DN:-}"

  if [[ -n "${SAVED_DOMAIN:-}" ]]; then
    log "Saved domain: ${SAVED_DOMAIN}"
  else
    warn "Saved domain is unavailable; it will be detected after authentication"
  fi

  if [[ -n "${SAVED_API_HOST:-}" ]]; then
    log "Saved API host: ${SAVED_API_HOST}"
  else
    warn "Saved API host is unavailable"
  fi
}

validate_leave_credentials() {
  local leave_login leave_password leave_token detected_domain
  local supplied_api_host=""

  if env_has_key API_HOST; then
    supplied_api_host="${API_HOST:-}"
    [[ -n "$supplied_api_host" ]] || die "API_HOST is empty in environment"
  fi

  case "${1:-load-state}" in
    state-loaded|service-ready) ;;
    *) load_join_env ;;
  esac
  [[ -z "$supplied_api_host" ]] || API_HOST="$supplied_api_host"

  if [[ "${1:-}" != "service-ready" ]]; then
    select_service_api_host || die "$(ui_text "Domain connection cancelled" "Подключение к домену отменено")"
  fi

  read_tty leave_login "$(ui_text "Enter domain administrator login:" "Введите логин администратора домена:")"
  read_secret_tty leave_password "$(ui_text "Enter domain administrator password:" "Введите пароль администратора домена:")"

  [[ -n "$leave_login" && -n "$leave_password" ]] || die "Login and password must be filled"

  activity_start "$(ui_text "Checking connection to the domain" "Проверка подключения к домену")"
  if [[ "${1:-}" != "service-ready" ]]; then
    install_md_server_certificate
  fi

  log "Authenticating domain administrator"
  if ! leave_token="$(api_auth_cookie "$leave_login" "$leave_password")" || [[ -z "$leave_token" ]]; then
    unset leave_password
    die "$(ui_text "Authentication failed. Please check login and password." "Ошибка аутентификации. Проверьте логин и пароль.")"
  fi

  log "Detecting domain via RootDSE"
  detected_domain="$(api_rootdse_domain "$leave_token")"
  [[ -n "$detected_domain" ]] || die "Failed to detect domain via RootDSE"

  detected_domain="$(echo "$detected_domain" | tr '[:upper:]' '[:lower:]')"

  if [[ -z "${SAVED_DOMAIN:-}" ]]; then
    SAVED_DOMAIN="$detected_domain"
    DOMAIN="$detected_domain"
  fi

  log "Saved domain: ${SAVED_DOMAIN}"
  log "Authenticated domain: ${detected_domain}"

  if [[ "$detected_domain" != "$SAVED_DOMAIN" ]]; then
    unset leave_password
    die "Domain mismatch. Saved domain is ${SAVED_DOMAIN}, but authenticated domain is ${detected_domain}"
  fi

  access_token="$leave_token"
  LOGIN="$leave_login"

  unset leave_password
  activity_stop

  log "Leave credentials validated"
}

start_services() {
  local services=()
  local ssh_service=""
  local sshd_bin

  validate_sssd_config
  systemctl daemon-reload >> "$LOG_FILE" 2>&1 \
    || die "Failed to reload systemd before starting SSSD"

  sshd_bin="$(find_executable sshd 2>/dev/null || true)"
  if [[ -n "$sshd_bin" ]]; then
    if "$sshd_bin" -t; then
      if systemctl is-active --quiet sshd.service 2>/dev/null; then
        ssh_service=sshd
      elif systemctl is-active --quiet ssh.service 2>/dev/null; then
        ssh_service=ssh
      fi

      if [[ -n "$ssh_service" ]]; then
        systemctl reload-or-restart "${ssh_service}.service" >/dev/null 2>&1 || \
          warn "Failed to reload active SSH service: ${ssh_service}"
      fi
    else
      warn "SSH configuration is invalid; SSH reload was skipped"
    fi
  fi

  systemctl enable sssd.service >> "$LOG_FILE" 2>&1 \
    || die "Failed to enable SSSD service"
  systemctl restart sssd.service >> "$LOG_FILE" 2>&1 \
    || die "Failed to start SSSD service"
  validate_sssd_service

  if [[ "${WITH_SALT:-0}" -eq 1 ]]; then
    services+=(salt-minion)
  fi

  for svc in "${services[@]}"; do
    if systemctl is-active --quiet "${svc}.service" 2>/dev/null; then
      log "ACTIVE: ${svc}"
    else
      warn "NOT ACTIVE: ${svc}"
      systemctl status "${svc}.service" --no-pager -l 2>/dev/null || true
    fi
  done
}

stop_domain_services() {
  systemctl stop sssd.service 2>/dev/null || true
  systemctl stop salt-minion.service 2>/dev/null || true
  systemctl disable salt-minion.service 2>/dev/null || true
}

remove_managed_files() {
  : # restore_one removes paths recorded as absent in the manifest.
}

restore_backups() {
  local managed_path managed_files failed=0 reapply_netplan=0 reload_networkd=0
  managed_files="$(sed -n 's/^FILE_.*_PATH=//p' "$MD_MANIFEST")" || return 1

  while IFS= read -r managed_path; do
    if ! grep -Fxq "$managed_path" <<< "$managed_files"; then
      # Rejoin can introduce this managed drop-in after the initial backup.
      [[ "${MD_RESTORE_OPERATION_ONLY:-0}" -ne 1 ]] || continue
      [[ -f "$managed_path" && ! -L "$managed_path" ]] || continue
      grep -Fxq '# Managed by MULTIDIRECTORY DNS' "$managed_path" || continue
      rm -f -- "$managed_path" || return 1
    fi
    case "$managed_path" in
      *.yaml) reapply_netplan=1 ;;
      *.conf) reload_networkd=1 ;;
    esac
  done < <(
    {
      printf '%s\n' "${MD_NETPLAN_DIR:-/etc/netplan}/00-multidirectory-dns.yaml" \
        /etc/systemd/network/*.network.d/00-multidirectory-dns.conf
      sed -n 's#^FILE_.*_PATH=\(/etc/systemd/network/[^/]*\.network\.d/00-multidirectory-dns\.conf\)$#\1#p' "$MD_MANIFEST"
    } | awk '!seen[$0]++'
  )

  if [[ -d "${MD_BACKUP_DIR}/alt-dns" ]]; then
    remove_alt_dns_runtime_sources || return 1
  fi
  while IFS= read -r managed_path; do
    managed_path="${managed_path#*=}"
    # resolvconf owns this file on ALT; restoring its copied snapshot directly
    # would break its hardlinks/symlinks and bypass the registered DNS sources.
    if [[ "$managed_path" == /etc/resolv.conf && -d "${MD_BACKUP_DIR}/alt-dns" ]]; then
      continue
    fi
    restore_one "$managed_path" || failed=1
  done < <(grep '^FILE_.*_PATH=' "$MD_MANIFEST")
  [[ "$failed" -eq 0 ]] || return 1
  if (( reapply_netplan )); then netplan apply || return 1; fi
  if (( reload_networkd )); then networkctl reload || return 1; fi
  if [[ -f "${MD_BACKUP_DIR}/alt-hostname.env" || -d "${MD_BACKUP_DIR}/alt-dns" ]]; then
    # NetworkManager caches its hostname separately from /etc/hostname and
    # derives the runtime DNS search suffix from that global value.
    restore_alt_hostname_state || return 1
  fi
  if [[ -d "${MD_BACKUP_DIR}/alt-dns" ]]; then
    restore_alt_dns_runtime_sources || return 1
  fi

  # Validate transaction snapshots for both Join/Leave and failed Rejoin.
  # Legacy profile restoration still only applies to full restoration.
  if [[ -f "${MD_BACKUP_DIR}/authselect.snapshot" || "${MD_RESTORE_OPERATION_ONLY:-0}" -ne 1 ]]; then
    restore_authselect_state || {
      warn "authselect state was not fully restored"
      return 1
    }
  fi

  if [[ "${MD_RESTORE_OPERATION_ONLY:-0}" -eq 1 ]]; then
    if [[ -n "${MD_OPERATION_NM_DNS_STATE:-}" ]]; then
      restore_networkmanager_dns_state "$MD_OPERATION_NM_DNS_STATE" || return 1
    fi
  else
    restore_networkmanager_dns_state "$MD_NM_DNS_STATE" || return 1
    restore_sssd_socket_state || warn "SSSD socket state was not fully restored"
  fi

  if is_altlinux && declare -F refresh_md_trust_store >/dev/null; then
    refresh_md_trust_store || return 1
  elif have_cmd update-ca-certificates; then
    update-ca-certificates >> "$LOG_FILE" 2>&1 || return 1
  elif have_cmd update-ca-trust; then
    update-ca-trust extract >> "$LOG_FILE" 2>&1 || return 1
  fi
}

validate_join_backup() {
  local path key rel existed
  [[ -n "${MD_BACKUP_DIR:-}" && -d "$MD_BACKUP_DIR" && -r "$MD_MANIFEST" ]] || return 1
  case "$MD_BACKUP_DIR" in "$MD_BACKUPS_ROOT"/join-*|"$MD_BACKUPS_ROOT"/rejoin-*) ;; *) return 1 ;; esac
  grep -q '^BACKUP_VERSION=1$' "$MD_MANIFEST" || return 1
  while IFS= read -r path; do
    key="$(backup_key "$path")"
    existed="$(sed -n "s/^${key}_EXISTED=//p" "$MD_MANIFEST" | tail -n1)"
    [[ "$existed" == 0 || "$existed" == 1 ]] || return 1
    rel="${path#/}"
    if [[ "$existed" == 1 && ! -e "$MD_BACKUP_DIR/files/$rel" && ! -L "$MD_BACKUP_DIR/files/$rel" ]]; then
      return 1
    fi
  done < <(managed_join_paths | awk '!seen[$0]++')

  while IFS= read -r path; do
    path="${path#*=}"
    key="$(backup_key "$path")"
    existed="$(sed -n "s/^${key}_EXISTED=//p" "$MD_MANIFEST" | tail -n1)"
    rel="${path#/}"
    [[ "$existed" == 0 || "$existed" == 1 ]] || return 1
    [[ "$existed" == 0 || -e "$MD_BACKUP_DIR/files/$rel" || -L "$MD_BACKUP_DIR/files/$rel" ]] || return 1
  done < <(grep '^FILE_.*_PATH=' "$MD_MANIFEST")
  if [[ -d "${MD_BACKUP_DIR}/alt-dns" ]]; then
    validate_alt_dns_backup || return 1
  fi
}

validate_restored_system() {
  local pam_file
  for pam_file in /etc/pam.d/common-auth /etc/pam.d/common-account /etc/pam.d/common-session /etc/pam.d/common-password; do
    [[ ! -e "$pam_file" ]] && continue
    [[ -s "$pam_file" ]] || { warn "PAM restore validation failed: $pam_file"; return 1; }
  done
  if [[ -f /etc/pam.d/common-auth ]] && ! grep -Eq 'pam_unix\.so|pam_localuser\.so' /etc/pam.d/common-auth; then
    warn "PAM restore validation failed: local authentication module missing"
    return 1
  fi
  if [[ -f /etc/nsswitch.conf ]]; then
    awk '$1 ~ /^(passwd|group):$/ && $0 ~ /(^|[[:space:]])files([[:space:]]|$)/ {ok[$1]=1} END {exit !(ok["passwd:"] && ok["group:"])}' /etc/nsswitch.conf || return 1
  fi
}

cleanup_domain_state() {
  if md_backup_exists /etc/krb5.keytab; then
    log "Keeping restored Kerberos keytab backup"
  elif md_is_tracked /etc/krb5.keytab; then
    rm -f /etc/krb5.keytab
  else
    log "Keeping untracked Kerberos keytab"
  fi

  find "${MD_STATE_DIR}" -mindepth 1 -maxdepth 1 -type d -name 'ktadd.*' -exec rm -rf -- {} + 2>/dev/null || true

  if [[ "${MD_PRESERVE_SSSD_CACHE:-0}" -ne 1 ]] && [[ -f "${MD_JOIN_ENV}" || -f "${MD_ROLLBACK_MARKER}" ]]; then
    rm -rf /var/lib/sss/db/* /var/lib/sss/mc/* 2>/dev/null || true
  fi

  if md_backup_exists /etc/salt/pki/minion; then
    log "Keeping restored Salt minion key backup"
  elif md_is_tracked /etc/salt/pki/minion; then
    rm -rf /etc/salt/pki/minion/* 2>/dev/null || true
  else
    log "Keeping untracked Salt minion key pair"
  fi

  find /var/cache/salt/minion/extmods/modules -mindepth 0 -maxdepth 0 -type d -empty -delete 2>/dev/null || true
  find /var/cache/salt/minion/extmods -mindepth 0 -maxdepth 0 -type d -empty -delete 2>/dev/null || true
  find /etc/systemd/resolved.conf.d -mindepth 0 -maxdepth 0 -type d -empty -delete 2>/dev/null || true
}

perform_local_rollback_cleanup() {
  local early_failure=0
  # New snapshots have an explicit mutation marker. Old backups retain their
  # previous cleanup behavior so interrupted operations remain recoverable.
  if [[ -f "${MD_BACKUP_DIR}/domain-services.state" && ! -f "${MD_BACKUP_DIR}/local-configuration-started" ]]; then
    early_failure=1
  fi
  if [[ "$early_failure" -eq 0 ]]; then stop_domain_services || true; fi
  remove_managed_files || return 1
  restore_backups || {
    activity_stop
    warn "Local rollback failed; backup and recovery metadata were preserved"
    return 1
  }
  MD_PRESERVE_SSSD_CACHE="$early_failure" cleanup_domain_state || return 1
  validate_restored_system || return 1
  restart_after_leave || return 1
  if [[ "$early_failure" -eq 0 ]]; then restore_domain_service_state || return 1; fi
}

restore_domain_service_state() {
  local unit enabled active snapshot="${MD_BACKUP_DIR}/domain-services.state"
  [[ -f "$snapshot" ]] || return 0
  while IFS='|' read -r unit enabled active; do
    case "$unit" in sssd.service|salt-minion.service) ;; *) return 1 ;; esac
    case "$enabled" in
      enabled) systemctl enable "$unit" >> "$LOG_FILE" 2>&1 || return 1 ;;
      enabled-runtime) systemctl enable --runtime "$unit" >> "$LOG_FILE" 2>&1 || return 1 ;;
      disabled) systemctl disable "$unit" >> "$LOG_FILE" 2>&1 || return 1 ;;
      masked|masked-runtime|static|indirect|generated|transient|linked|linked-runtime|alias) ;;
      *) return 1 ;;
    esac
    if [[ "$active" == active ]]; then
      systemctl restart "$unit" >> "$LOG_FILE" 2>&1 || return 1
    else
      systemctl stop "$unit" >> "$LOG_FILE" 2>&1 || return 1
    fi
  done < "$snapshot"
}

recover_incomplete_join_state() {
  local backup_kind

  warn "$(ui_text "The previous join did not finish. Completing local rollback before retrying." "Предыдущее присоединение не завершилось. Перед новой попыткой завершается локальный откат.")"
  activity_start "$(ui_text "Restoring local configuration" "Восстановление локальной конфигурации")"

  mkdir -p "${MD_STATE_DIR}"
  touch "${MD_ROLLBACK_MARKER}"

  if ! load_active_backup || ! validate_join_backup; then
    die "Active join backup is missing or corrupted"
  fi

  backup_kind="$(sed -n 's/^BACKUP_KIND=//p' "$MD_MANIFEST" | tail -n1)"
  MD_TRANSACTION_OPERATION="$backup_kind"
  write_transaction_state ROLLBACK_IN_PROGRESS "$backup_kind" || return 1
  case "$backup_kind" in
    rejoin)
      warn "$(ui_text "An interrupted Rejoin was found; restoring the configuration from immediately before Rejoin." "Обнаружен прерванный Rejoin; восстанавливается конфигурация непосредственно перед Rejoin.")"
      MD_RESTORE_OPERATION_ONLY=1
      perform_local_rollback_cleanup || return 1
      MD_RESTORE_OPERATION_ONLY=0
      printf 'RESTORED_AT=%q\n' "$(date --iso-8601=seconds)" >> "$MD_MANIFEST"
      rm -f "$MD_PENDING_BACKUP" "$MD_ROLLBACK_MARKER" "$MD_TRANSACTION_STATE"
      MD_OPERATION_NM_DNS_STATE=""
      activity_stop
      ok "$(ui_text "Interrupted Rejoin state was recovered" "Состояние прерванного Rejoin восстановлено")"
      return 0
      ;;
    join) ;;
    *) die "Active backup has an invalid BACKUP_KIND: ${backup_kind:-empty}" ;;
  esac

  perform_local_rollback_cleanup || return 1

  # Keep the marker and backups if the process is interrupted. Remove the
  # transaction directory only after all local recovery steps have returned.
  rm -rf "${MD_STATE_DIR}"
  activity_stop
  ok "$(ui_text "Incomplete join state was recovered" "Состояние незавершённого присоединения восстановлено")"
}

restart_after_leave() {
  systemctl daemon-reload || true
  if have_cmd syslog-ng && syslog-ng --syntax-only >> "$LOG_FILE" 2>&1; then
    systemctl reload syslog-ng >> "$LOG_FILE" 2>&1 || true
  fi
  systemctl restart systemd-resolved.service 2>/dev/null || true
  systemctl restart ssh.service 2>/dev/null || true
  systemctl restart sshd.service 2>/dev/null || true
}

perform_local_leave_cleanup() {
  log "Starting local leave cleanup"
  activity_start "$(ui_text "Restoring local configuration" "Восстановление локальной конфигурации")"
  stop_domain_services
  remove_managed_files
  restore_backups || die "Original configuration could not be fully restored"
  cleanup_domain_state

  validate_restored_system || die "Restored PAM/NSS configuration validation failed"
  restore_domain_service_state || die "Original service state could not be fully restored"
  printf 'RESTORED_AT=%q\n' "$(date --iso-8601=seconds)" >> "$MD_MANIFEST"
  rm -rf "$MD_STATE_DIR"

  restart_after_leave

  log "Local leave cleanup completed"
  activity_stop
  if [[ "${MD_DOMAIN_SWITCH_ACTIVE:-0}" == "1" ]]; then
    ok "$(ui_text "Old local domain membership removed" "Локальное членство в старом домене удалено")"
  else
    if [[ "${1:-}" == offline ]]; then
      user_ok "$(ui_text "Local domain leave completed" "Локальный выход из домена завершён")"
    else
      user_ok "$(ui_text "Successfully left domain ${DOMAIN}" "Выход из домена ${DOMAIN} завершён")"
    fi
    user_info "$(ui_text "System reboot is recommended" "Рекомендуется перезагрузить компьютер")"
  fi
}

perform_authenticated_leave() {
  if ! load_active_backup || ! validate_join_backup; then
    die "Active join backup is missing or corrupted"
  fi

  activity_start "$(ui_text "Removing the computer from the domain" "Удаление компьютера из домена")"
  log "Starting remote domain cleanup"
  delete_salt_minion_key_on_leave
  disable_computer_account_on_leave
  log "Remote domain cleanup step completed"

  perform_local_leave_cleanup
}

leave_domain_locally_for_switch() {
  need_root
  setup_logging
  info "$(ui_text "Removing local membership in the unavailable old domain" "Удаление локального членства в недоступном старом домене")"
  load_os_release

  if recoverable_incomplete_join_detected; then
    recover_incomplete_join_state
    detect_domain_state
    if [[ "$DETECTED_DOMAIN_STATE" == "not_joined" ]]; then
      user_ok "$(ui_text "Incomplete Join was recovered; the computer is not joined" "Незавершённый Join восстановлен; компьютер не состоит в домене")"
      return 0
    fi
  fi

  need_cmd awk
  need_cmd sed
  need_cmd tr

  if ! load_active_backup || ! validate_join_backup; then
    die "$(ui_text "The pre-join backup is missing or corrupted; local domain switch cannot continue safely" "Исходная резервная копия отсутствует или повреждена; безопасный локальный переход в другой домен невозможен")"
  fi
  ok "$(ui_text "Backup validated" "Резервная копия проверена")"
  log "Old-domain LDAP computer and Salt objects remain on the old server"

  perform_local_leave_cleanup
}

probe_leave_domain_api() {
  local status

  valid_api_host "$API_HOST" && pin_api_host "$API_HOST" || return 1
  # This read-only probe sends no credentials. TLS trust is verified separately
  # before authentication. An available POST-only auth route can return 405.
  status="$(curl -ksS "${API_CURL_RESOLVE[@]}" --connect-timeout "$API_CONNECT_TIMEOUT" \
    --max-time "$API_CONNECT_TIMEOUT" -o /dev/null -w '%{http_code}' \
    "https://${API_HOST}/api/auth/" 2>>"$LOG_FILE")" || return 1
  log "Leave API probe: host=${API_HOST}; HTTP ${status}"
  case "$status" in
    2[0-9][0-9]|401|403|405|422) return 0 ;;
    *) return 1 ;;
  esac
}

confirm_offline_leave() {
  local choice

  warn "$(ui_text "The domain server is unavailable (${API_HOST:-unknown})." "Сервер домена недоступен (${API_HOST:-адрес неизвестен}).")"
  user_info "$(ui_text "Local leave restores the pre-join configuration. The computer account and any Salt key remain on the server." "Локальный выход восстановит настройки до присоединения. Учётная запись компьютера и ключ Salt, если они есть, останутся на сервере.")"
  while true; do
    choice=""
    read_tty choice "$(ui_text "Leave the domain locally? 1) Yes  2) Cancel [2]:" "Выйти из домена локально? 1) Да  2) Отмена [2]:")" || return 1
    case "$choice" in
      1) return 0 ;;
      2|"") return 1 ;;
      *) warn "$(ui_text "Enter 1 or 2" "Введите 1 или 2")" ;;
    esac
  done
}

leave_domain() {
  local saved_leave_domain

  need_root
  setup_logging
  load_os_release

  if recoverable_incomplete_join_detected; then
    recover_incomplete_join_state
    detect_domain_state
    if [[ "$DETECTED_DOMAIN_STATE" == "not_joined" ]]; then
      user_ok "$(ui_text "Incomplete Join was recovered; the computer is not joined" "Незавершённый Join восстановлен; компьютер не состоит в домене")"
      return 0
    fi
  fi

  need_cmd curl
  need_cmd jq
  need_cmd getent
  need_cmd awk
  need_cmd tr

  if ! load_active_backup || ! validate_join_backup; then
    die "$(ui_text "The pre-join backup is missing or corrupted; safe Leave cannot continue" "Исходная резервная копия отсутствует или повреждена; безопасный выход из домена невозможен")"
  fi
  ok "$(ui_text "Backup validated" "Резервная копия проверена")"

  load_join_env
  saved_leave_domain="$DOMAIN"
  API_HOST="${API_HOST:-$DOMAIN}"
  if [[ -n "$saved_leave_domain" ]]; then
    user_info "$(ui_text "Leaving domain ${DOMAIN}" "Выход из домена ${DOMAIN}")"
  fi

  info "$(ui_text "Checking domain server availability" "Проверка доступности сервера домена")"
  if ! probe_leave_domain_api; then
    log "Leave API probe failed: host=${API_HOST:-unknown}"
    if confirm_offline_leave; then
      perform_local_leave_cleanup offline
    else
      user_info "$(ui_text "Domain leave cancelled" "Выход из домена отменён")"
    fi
    return
  fi

  install_md_server_certificate
  info "$(ui_text "Authenticating directory administrator" "Проверка аутентификации администратора каталога")"
  validate_leave_credentials service-ready
  ok "$(ui_text "Directory administrator authentication succeeded" "Аутентификация администратора каталога выполнена успешно")"

  if [[ -z "$saved_leave_domain" ]]; then
    user_info "$(ui_text "Leaving domain ${DOMAIN}" "Выход из домена ${DOMAIN}")"
  fi
  perform_authenticated_leave
}

rollback_local_changes() {
  local code="$1"

  warn "$(ui_text "Join failed with exit code ${code}" "Присоединение завершилось ошибкой с кодом ${code}")"
  warn "$(ui_text "Rolling back local configuration changes" "Выполняется откат локальных изменений")"
  warn "$(ui_text "Server-side objects created via API are not removed by local rollback" "Объекты, созданные на сервере через API, не удаляются локальным откатом")"
  activity_start "$(ui_text "Restoring local configuration" "Восстановление локальной конфигурации")"

  mkdir -p "${MD_STATE_DIR}"
  touch "${MD_ROLLBACK_MARKER}"
  write_transaction_state ROLLBACK_IN_PROGRESS "${MD_TRANSACTION_OPERATION:-join}" || return 1

  perform_local_rollback_cleanup || return 1

  # A completed rollback must not look like an active managed join on the next
  # run. If the process is interrupted before this point, the marker remains
  # and the next normal Join action resumes recovery.
  printf 'RESTORED_AT=%q\n' "$(date --iso-8601=seconds)" >> "$MD_MANIFEST"
  rm -rf "${MD_STATE_DIR}"

  activity_stop
  user_ok "$(ui_text "Rollback completed" "Откат завершён")"
}

on_join_error() {
  local code=$?

  trap - ERR INT TERM
  report_unexpected_join_failure "$code"
  MD_JOIN_ROLLBACK_ACTIVE=0

  rollback_local_changes "$code"

  exit "$code"
}

on_join_signal() {
  local code=130

  trap - ERR INT TERM
  MD_JOIN_ROLLBACK_ACTIVE=0

  activity_stop
  warn "$(ui_text "Domain join was interrupted" "Присоединение к домену прервано")"
  report_join_failure_status
  rollback_local_changes "$code"

  exit "$code"
}

validate_internal_modules() {
  local helper
  local -a required_helpers=(
    create_join_backup md_backup_once restore_one rollback_local_changes
    build_sssd_conf install_pam_config install_nsswitch_config
    validate_sssd_config validate_no_password_based_sssd_auth
    select_keytab_host_principal configure_sssd_keytab_principal
  )

  if is_astra_se; then
    required_helpers+=(
      astra_parsec_mswitch_available install_astra_parsec_sssd_packages
      write_astra_parsec_sssd_conf validate_astra_parsec_sssd_config_or_rollback
      configure_astra_parsec_mswitch restart_astra_parsec_sssd_or_rollback
    )
  fi

  info "$(ui_text "Validating internal modules" "Проверка внутренних модулей")"
  for helper in "${required_helpers[@]}"; do
    declare -F "$helper" >/dev/null 2>&1 || die "Required internal helper is not loaded: ${helper}"
  done
  ok "$(ui_text "Internal modules loaded" "Внутренние модули загружены")"
}

preflight() {
  need_root
  setup_logging
  load_os_release
  check_system_capabilities

  need_cmd curl
  need_cmd jq
  need_cmd dig
  need_cmd getent
  need_cmd file
  need_cmd sed
  need_cmd awk
  need_cmd tr
  need_cmd hostname
  need_cmd klist
  need_cmd kinit
  need_cmd ldapwhoami
  need_cmd sort

  validate_internal_modules

  normalize_files_eol
}
