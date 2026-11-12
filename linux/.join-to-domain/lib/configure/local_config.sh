build_sssd_conf() {
  need_dir "$SSSD_CONF_D_SRC"
  need_file "$DEFAULT_SSSD_SRC"

  mkdir -p /etc/sssd
  chmod 700 /etc/sssd

  md_backup_once /etc/sssd/sssd.conf

  if [[ -d /etc/sssd/conf.d ]]; then
    md_backup_once /etc/sssd/conf.d
    if is_astra_se; then
      log "Astra SE detected: preserving existing SSSD snippets in /etc/sssd/conf.d"
    else
      rm -rf /etc/sssd/conf.d
      log "Removed old SSSD snippets from /etc/sssd/conf.d"
    fi
  fi

  mkdir -p /etc/sssd/conf.d
  chown root:root /etc/sssd/conf.d
  chmod 700 /etc/sssd/conf.d

  cp "$DEFAULT_SSSD_SRC" /etc/sssd/sssd.conf
  apply_placeholders_to_file /etc/sssd/sssd.conf

  chown root:root /etc/sssd/sssd.conf
  chmod 600 /etc/sssd/sssd.conf
  chmod 700 /etc/sssd

  md_track /etc/sssd/sssd.conf

  disable_sssd_socket_activation_if_needed

  log "Built SSSD config from template: ${DEFAULT_SSSD_SRC}"
  if is_astra_se; then
    log "Astra SE detected: SSSD conf.d preserved: /etc/sssd/conf.d"
  else
    log "SSSD conf.d kept empty: /etc/sssd/conf.d"
  fi
}

pam_has_module() {
  local file="$1"
  local module="$2"

  [[ -f "$file" ]] || return 1
  grep -Eq "^[[:space:]]*[^#].*[[:space:]]${module}([[:space:]]|$)" "$file" 2>/dev/null
}

pam_insert_before_first_module() {
  local file="$1"
  local anchor_module="$2"
  local line="$3"
  local tmp

  [[ -f "$file" ]] || die "PAM file not found: ${file}"

  tmp="$(mktemp)"
  awk -v anchor="${anchor_module}" -v insert_line="${line}" '
    BEGIN { inserted=0 }
    inserted == 0 && $0 !~ /^[[:space:]]*#/ && $0 ~ ("[[:space:]]" anchor "([[:space:]]|$)") {
      print insert_line
      inserted=1
    }
    { print }
    END {
      if (inserted == 0) {
        print insert_line
      }
    }
  ' "$file" > "$tmp" || {
    rm -f "$tmp"
    die "Failed to patch PAM file: ${file}"
  }

  cat "$tmp" > "$file"
  rm -f "$tmp"
}

pam_append_if_missing() {
  local file="$1"
  local module="$2"
  local line="$3"

  pam_has_module "$file" "$module" && return 0

  md_backup_once "$file"
  pam_insert_before_first_module "$file" pam_deny.so "$line"
  md_track "$file"
  log "Patched PAM file: ${file} (${module})"
}

patch_pam_before_if_missing() {
  local file="$1"
  local module="$2"
  local anchor_module="$3"
  local line="$4"

  pam_has_module "$file" "$module" && return 0

  md_backup_once "$file"
  pam_insert_before_first_module "$file" "$anchor_module" "$line"
  md_track "$file"
  log "Patched PAM file: ${file} (${module})"
}

install_astra_se_pam_config() {
  log "Astra SE detected: preserving PARSEC-aware PAM stack"

  patch_pam_before_if_missing /etc/pam.d/common-auth pam_sss.so pam_unix.so \
    "auth sufficient                        pam_sss.so try_first_pass"
  patch_pam_before_if_missing /etc/pam.d/common-account pam_sss.so pam_unix.so \
    "account sufficient                      pam_sss.so"
  pam_append_if_missing /etc/pam.d/common-password pam_sss.so \
    "password [success=1 default=ignore]     pam_sss.so use_authtok"

  if ! pam_has_module /etc/pam.d/common-session pam_sss.so; then
    md_backup_once /etc/pam.d/common-session
    printf '%s\n' "session optional                        pam_sss.so" >> /etc/pam.d/common-session
    md_track /etc/pam.d/common-session
    log "Patched PAM file: /etc/pam.d/common-session (pam_sss.so)"
  fi

  if ! pam_has_module /etc/pam.d/common-session pam_mkhomedir.so; then
    md_backup_once /etc/pam.d/common-session
    printf '%s\n' "session optional                        pam_mkhomedir.so skel=/etc/skel umask=0022" >> /etc/pam.d/common-session
    md_track /etc/pam.d/common-session
    log "Patched PAM file: /etc/pam.d/common-session (pam_mkhomedir.so)"
  fi

  if ! pam_has_module /etc/pam.d/common-session pam_kiosk2.so; then
    die "Astra SE PAM safety check failed: /etc/pam.d/common-session lacks pam_kiosk2.so"
  fi

  log "Astra SE PAM stack preserved"
}

uses_authselect() {
  is_redos_or_rhel_like && have_cmd authselect
}

verify_authselect_nss() {
  local file="${1:-/etc/nsswitch.conf}" db
  authselect check >> "$LOG_FILE" 2>&1 || die "authselect configuration check failed"
  for db in passwd group; do
    awk -v db="$db" '
      $1 == db ":" { for (i=2; i<=NF; i++) { if ($i ~ /^#/) break; if ($i == "sss") found=1 } }
      END { exit !found }
    ' "$file" || die "NSS database ${db} does not use SSSD"
  done
  log "authselect NSS/PAM configuration verified"
}

install_pam_config() {
  if is_redos_or_rhel_like; then
    if have_cmd authselect; then
      [[ -f "${MD_BACKUP_DIR}/authselect.snapshot" ]] \
        || die "authselect configuration has no pre-change snapshot"
      authselect select sssd with-mkhomedir --force >> "$LOG_FILE" 2>&1 \
        || die "Failed to configure authselect SSSD profile"
      verify_authselect_nss
    fi

    systemctl enable --now oddjobd.service 2>/dev/null || true
    return 0
  fi

  if is_altlinux; then
    need_dir "$PAM_D_SRC"

    [[ -f "${PAM_D_SRC}/alt-system-auth" ]] && install_local_file "${PAM_D_SRC}/alt-system-auth" /etc/pam.d/system-auth 0644
    [[ -f "${PAM_D_SRC}/alt-su" ]] && install_local_file "${PAM_D_SRC}/alt-su" /etc/pam.d/su 0644
    [[ -f "${PAM_D_SRC}/alt-sshd" ]] && install_local_file "${PAM_D_SRC}/alt-sshd" /etc/pam.d/sshd 0644
    [[ -f "${PAM_D_SRC}/alt-gdm-password" && -f /etc/pam.d/gdm-password ]] && install_local_file "${PAM_D_SRC}/alt-gdm-password" /etc/pam.d/gdm-password 0644
    [[ -f "${PAM_D_SRC}/alt-login" && -f /etc/pam.d/login ]] && install_local_file "${PAM_D_SRC}/alt-login" /etc/pam.d/login 0644
    [[ -f "${PAM_D_SRC}/alt-common-login" && -f /etc/pam.d/common-login ]] && install_local_file "${PAM_D_SRC}/alt-common-login" /etc/pam.d/common-login 0644

    md_backup_once /usr/bin/sudo
    chmod 4711 /usr/bin/sudo 2>/dev/null || true
    return 0
  fi

  if is_astra_se; then
    install_astra_se_pam_config
    return 0
  fi

  if is_deb_based; then
    if [[ -d "$PAM_D_SRC" ]]; then
      [[ -f "${PAM_D_SRC}/common-auth" ]] && install_local_file "${PAM_D_SRC}/common-auth" /etc/pam.d/common-auth 0644
      [[ -f "${PAM_D_SRC}/common-account" ]] && install_local_file "${PAM_D_SRC}/common-account" /etc/pam.d/common-account 0644
      [[ -f "${PAM_D_SRC}/common-session" ]] && install_local_file "${PAM_D_SRC}/common-session" /etc/pam.d/common-session 0644
      [[ -f "${PAM_D_SRC}/common-password" ]] && install_local_file "${PAM_D_SRC}/common-password" /etc/pam.d/common-password 0644
    else
    pam-auth-update --enable mkhomedir >> "$LOG_FILE" 2>&1 || true
    fi
  fi
}

restore_authselect_state() {
  local -a authselect_args=()
  local saved_arg
  local -a line_args=()

  # New backups restore /etc/authselect and its NSS/PAM links as one
  # filesystem snapshot. Selecting again would overwrite that exact state.
  if [[ -f "${MD_BACKUP_DIR:-}/authselect.snapshot" ]]; then
    if [[ -f "$MD_BACKUP_DIR/authselect.valid" ]]; then
      have_cmd authselect && authselect check >> "$LOG_FILE" 2>&1 || {
        warn "Restored authselect configuration failed validation"
        return 1
      }
    fi
    log "Restored authselect from the NSS/PAM filesystem snapshot"
    return 0
  fi

  [[ -f "$MD_AUTHSELECT_STATE" ]] || return 0
  have_cmd authselect || {
    warn "Cannot restore authselect profile: authselect is unavailable"
    return 1
  }

  while IFS= read -r saved_arg || [[ -n "$saved_arg" ]]; do
    IFS=$' \t\r' read -r -a line_args <<< "$saved_arg"
    authselect_args+=("${line_args[@]}")
  done < "$MD_AUTHSELECT_STATE"
  (( ${#authselect_args[@]} > 0 )) || {
    warn "Cannot restore authselect profile: saved profile is empty"
    return 1
  }

  authselect select "${authselect_args[@]}" --force >> "$LOG_FILE" 2>&1 || {
    warn "Failed to restore authselect profile: ${authselect_args[*]}"
    return 1
  }

  rm -f "$MD_AUTHSELECT_STATE"
  log "Restored authselect profile: ${authselect_args[*]}"
}

install_accountsservice_cache_helper() {
  [[ -f "$ACCOUNTSERVICE_HELPER_SRC" ]] || return 0

  install_local_file "$ACCOUNTSERVICE_HELPER_SRC" "$ACCOUNTSERVICE_HELPER_DST" 0755
}

install_profile_config() {
  [[ -d "$PROFILE_D_SRC" ]] || return 0

  copy_dir_files "$PROFILE_D_SRC" /etc/profile.d 0644
}

patch_nsswitch_database() {
  local db="$1"
  local service="$2"
  local file=/etc/nsswitch.conf
  local tmp

  [[ -f "$file" ]] || die "NSS configuration not found: ${file}"

  tmp="$(mktemp)"
  awk -v db="${db}" -v service="${service}" '
    BEGIN { changed=0 }
    $0 ~ "^[[:space:]]*" db ":" {
      if ($0 !~ ("(^|[[:space:]])" service "([[:space:]]|$)")) {
        print $0 " " service
      } else {
        print
      }
      changed=1
      next
    }
    { print }
    END {
      if (changed == 0) {
        printf "%s: files %s\n", db, service
      }
    }
  ' "$file" > "$tmp" || {
    rm -f "$tmp"
    die "Failed to patch ${file}"
  }

  cat "$tmp" > "$file"
  rm -f "$tmp"
}

remove_nsswitch_database_service() {
  local db="$1"
  local service="$2"
  local file=/etc/nsswitch.conf
  local tmp

  [[ -f "$file" ]] || die "NSS configuration not found: ${file}"

  tmp="$(mktemp)"
  awk -v db="${db}" -v service="${service}" '
    $0 ~ "^[[:space:]]*" db ":" {
      out = $1
      kept = 0
      for (i = 2; i <= NF; i++) {
        if ($i == service) {
          continue
        }
        out = out " " $i
        kept = 1
      }
      if (kept == 0) {
        out = out " files"
      }
      print out
      next
    }
    { print }
  ' "$file" > "$tmp" || {
    rm -f "$tmp"
    die "Failed to patch ${file}"
  }

  cat "$tmp" > "$file"
  rm -f "$tmp"
}

install_nsswitch_config() {
  if uses_authselect; then
    log "Configuring NSS/PAM via authselect; preserving /etc/nsswitch.conf"
    return 0
  fi
  if ! is_astra_se; then
    install_local_file "$NSSWITCH_SRC" /etc/nsswitch.conf 0644
    return 0
  fi

  log "Astra SE detected: patching /etc/nsswitch.conf without replacing it"
  md_backup_once /etc/nsswitch.conf

  patch_nsswitch_database passwd sss
  patch_nsswitch_database group sss
  patch_nsswitch_database shadow sss
  remove_nsswitch_database_service sudoers sss
  patch_nsswitch_database netgroup sss
  patch_nsswitch_database automount sss

  chmod 0644 /etc/nsswitch.conf
  md_track /etc/nsswitch.conf
  log "Patched NSS configuration: /etc/nsswitch.conf"
}

install_static_configs() {
  # Persist the point at which rollback may need to stop domain services and
  # discard caches produced by this configuration. TLS/DNS preflight is earlier.
  touch "${MD_BACKUP_DIR}/local-configuration-started"
  local sshd_bin

  log "Installing config files"

  install_local_file "$KRB5_SRC" /etc/krb5.conf 0644
  apply_placeholders_to_file /etc/krb5.conf

  install_nsswitch_config

  sshd_bin="$(find_executable sshd 2>/dev/null || true)"
  if [[ -n "$sshd_bin" ]]; then
    mkdir -p /etc/ssh/sshd_config.d
    install_local_file "$SSH_MD_SRC" /etc/ssh/sshd_config.d/ssh_md.conf 0644
  else
    log "SSH server is not installed; skipping SSH domain configuration"
  fi

  build_sssd_conf
  remove_legacy_sssd_capability_override
  configure_sssd_capability_logging
  install_accountsservice_cache_helper
  install_profile_config
  install_pam_config

  if [[ -d "$SUDOERS_D_SRC" ]]; then
    mkdir -p /etc/sudoers.d
    copy_dir_files "$SUDOERS_D_SRC" /etc/sudoers.d 0440
    apply_placeholders_in_dir /etc/sudoers.d
    find /etc/sudoers.d -type f -exec chmod 0440 {} \; 2>/dev/null || true
    validate_sudoers
  fi

  if [[ -d "$RESOLVED_CONF_D_SRC" ]]; then
    mkdir -p /etc/systemd/resolved.conf.d
    copy_dir_files "$RESOLVED_CONF_D_SRC" /etc/systemd/resolved.conf.d 0644
    apply_placeholders_in_dir /etc/systemd/resolved.conf.d
  fi

  if [[ "${WITH_SALT:-0}" -eq 1 ]]; then
    if [[ -d "$SALT_SRC" ]]; then
      mkdir -p /etc/salt
      copy_dir_files "$SALT_SRC" /etc/salt 0644
      apply_placeholders_in_dir /etc/salt
    fi

    # install_salt_custom_modules
  else
    log "Community edition: Salt config files are skipped"
  fi
}

configure_sssd_capability_logging() {
  local conf="$MD_SYSLOG_NG_CONF" dropin="$MD_SYSLOG_NG_CAPABILITIES_CONF"
  local tmp filter

  is_astra_se || return 0
  have_cmd syslog-ng || return 0
  [[ -f "$conf" ]] || return 0
  # Astra's syslog-ng sends SSSD alert messages directly to root's TTY,
  # bypassing stdout/stderr. Exclude only this diagnostic from console routes.
  filter='filter { not (program("^sssd$") and message("^Those capabilities aren.t needed and can be removed:")); };'
  if ! grep -Eq '^[[:space:]]*source s_src[[:space:]]*\{' "$conf" \
    || ! grep -Fq '@include "/etc/syslog-ng/conf.d/*.conf"' "$conf"; then
    warn "Custom syslog-ng configuration detected; SSSD capability routing was skipped"
    return 0
  fi

  tmp="$(mktemp)" || die "Cannot create syslog-ng configuration draft"
  awk -v filter="$filter" '
    /^[[:space:]]*log[[:space:]]*\{/ && /destination\(d_(console|console_all|xconsole)\)/ {
      if (index($0, filter) == 0) sub(/destination\(/, filter " destination(")
    }
    { print }
  ' "$conf" > "$tmp"

  md_backup_once "$conf"
  md_backup_once "$dropin"
  cat "$tmp" > "$conf"
  rm -f "$tmp"
  mkdir -p "$(dirname "$dropin")"
  cat > "$dropin" <<'EOF'
# MultiDirectory: preserve SSSD's multiline capability diagnostic in the join log.
destination d_md_sssd_capabilities {
  file("/var/log/multidirectory-join.log" owner("root") group("root") perm(0600));
};
log {
  source(s_src);
  filter { program("^sssd$") and message("^Those capabilities aren.t needed and can be removed:"); };
  destination(d_md_sssd_capabilities);
};
EOF
  chmod 0644 "$dropin"
  md_track "$conf"
  md_track "$dropin"
  syslog-ng --syntax-only >> "$LOG_FILE" 2>&1 \
    || die "Invalid syslog-ng configuration after configuring SSSD capability logging"
  systemctl reload syslog-ng >> "$LOG_FILE" 2>&1 \
    || die "Failed to reload syslog-ng after configuring SSSD capability logging"
  log "SSSD capability diagnostics routed to ${LOG_FILE} instead of root consoles"
}

remove_legacy_sssd_capability_override() {
  local override="$SSSD_SYSTEMD_OVERRIDE_DST"

  [[ -f "$override" ]] || return 0
  grep -Eq '^[[:space:]]*CapabilityBoundingSet=[[:space:]]*$' "$override" || return 0

  md_backup_once "$override"
  if cmp -s "$override" <(printf '%s\n' \
      '[Service]' \
      '# SSSD reports these vendor-unit capabilities as unused with alert priority.' \
      '# Reset the vendor CapabilityBoundingSet to the empty set as SSSD recommends.' \
      'CapabilityBoundingSet='); then
    rm -- "$override"
  else
    sed -i '/^[[:space:]]*CapabilityBoundingSet=[[:space:]]*$/d' "$override"
  fi

  systemctl daemon-reload >> "$LOG_FILE" 2>&1 \
    || die "Failed to reload systemd after removing the SSSD capability override"
  log "Removed empty SSSD CapabilityBoundingSet from ${override}"
}

create_computer_object_if_needed() {
  local computer_dn exists_dn exists_uac search_resp add_resp add_http add_body
  local search_count search_filter

  computer_dn="cn=${HOSTNAME},${LDAP_COMPUTER_OU}"
  COMPUTER_DN="$computer_dn"

  log "Checking whether computer ${HOSTNAME} exists in the domain"

  search_filter="(&(objectClass=computer)(|(cn=${HOSTNAME})(sAMAccountName=${HOSTNAME})(sAMAccountName=${HOSTNAME}\$)(servicePrincipalName=host/${FQDN})))"
  search_resp="$(
    api_search "${access_token}" "${LDAP_BASE_DN}" 2 "$search_filter" '["cn","userAccountControl"]' 10
  )" || die "Failed to check whether computer object exists in LDAP"

  search_count="$(printf '%s' "$search_resp" | jq -r '[.search_result[]? | select(.object_name != null)] | length' 2>/dev/null)" \
    || die "Invalid computer search response from LDAP"
  [[ "$search_count" =~ ^[0-9]+$ ]] || die "Invalid computer search response from LDAP"
  if (( search_count > 1 )); then
    printf '%s' "$search_resp" | jq -r '.search_result[]?.object_name // empty' 2>/dev/null \
      | while IFS= read -r candidate_dn; do log "Duplicate computer candidate: ${candidate_dn}"; done
    die "Several matching computer objects were found in LDAP; resolve duplicates before continuing"
  fi

  exists_dn="$(
    printf '%s' "$search_resp" \
      | jq -r '.search_result[0].object_name // empty' 2>/dev/null || true
  )"
  exists_uac="$(
    printf '%s' "$search_resp" \
      | jq -r '.search_result[0].partial_attributes[]? | select(.type=="userAccountControl") | .vals[0] // empty' 2>/dev/null || true
  )"

  if [[ -n "${exists_dn}" ]]; then
    info "Computer already exists in LDAP, creation skipped"
    COMPUTER_DN="$exists_dn"
    enable_computer_account_if_disabled "${exists_dn}" "${exists_uac}"
    return 0
  fi

  log "Creating computer object: ${computer_dn}"

  add_resp="$(
    curl -sS "${API_CURL_RESOLVE[@]}" -w "\n%{http_code}" \
      --connect-timeout "${API_CONNECT_TIMEOUT}" \
      --max-time "${API_MAX_TIME}" \
      -X POST "https://${API_HOST}/api/entry/add" \
      -H 'accept: application/json' \
      -H 'Content-Type: application/json' \
      -H "Cookie: id=${access_token}" \
      -d "{
        \"entry\": \"${computer_dn}\",
        \"attributes\": [
          { \"type\": \"objectClass\", \"vals\": [\"top\", \"computer\"] },
          { \"type\": \"description\", \"vals\": [\"\"] }
        ]
      }" 2>&1
  )" || true

  add_http="$(echo "$add_resp" | tail -n1)"
  add_body="$(echo "$add_resp" | sed '$d')"

  if [[ ! "$add_http" =~ ^2[0-9][0-9]$ ]]; then
    die "Failed to create computer object ${computer_dn}. HTTP ${add_http}: ${add_body}"
  fi

  log "Computer object created: ${computer_dn}"
  enable_computer_account "${computer_dn}"
}

keytab_find_principal_case_insensitive() {
  local keytab="$1"
  local expected="$2"

  LC_ALL=C klist -k "$keytab" 2>/dev/null \
    | awk -v expected="$expected" '
        BEGIN { wanted = tolower(expected) }
        NF && tolower($NF) == wanted { print $NF; exit }
      '
}

select_keytab_host_principal() {
  local keytab="${1:-/etc/krb5.keytab}"
  local expected principal

  KEYTAB_HOST_PRINCIPAL=""
  for expected in "host/${FQDN}@${REALM}" "host/${HOSTNAME}@${REALM}"; do
    principal="$(keytab_find_principal_case_insensitive "$keytab" "$expected")"
    if [[ -n "$principal" ]]; then
      KEYTAB_HOST_PRINCIPAL="$principal"
      log "Selected keytab host principal: ${KEYTAB_HOST_PRINCIPAL}"
      return 0
    fi
  done

  return 1
}

configure_sssd_keytab_principal() {
  local sssd_conf="${1:-/etc/sssd/sssd.conf}"
  local tmp

  [[ -n "${KEYTAB_HOST_PRINCIPAL:-}" ]] \
    || die "Cannot configure SSSD: keytab host principal is not selected"
  [[ -f "$sssd_conf" ]] || die "Cannot configure SSSD: file not found: ${sssd_conf}"

  md_backup_once "$sssd_conf"
  tmp="$(mktemp "${sssd_conf}.tmp.XXXXXX")"
  if ! awk -v principal="$KEYTAB_HOST_PRINCIPAL" '
      BEGIN { updated = 0 }
      /^[[:space:]]*ldap_sasl_authid[[:space:]]*=/ {
        print "ldap_sasl_authid = " principal
        updated++
        next
      }
      { print }
      END { if (updated == 0) exit 1 }
    ' "$sssd_conf" > "$tmp"; then
    rm -f "$tmp"
    die "Cannot configure SSSD: ldap_sasl_authid setting was not found"
  fi

  mv -f "$tmp" "$sssd_conf"
  chown root:root "$sssd_conf" 2>/dev/null || true
  chmod 600 "$sssd_conf"
  md_track "$sssd_conf"
  log "Configured SSSD ldap_sasl_authid from keytab: ${KEYTAB_HOST_PRINCIPAL}"
}

validate_keytab() {
  log "Checking keytab"

  klist -k /etc/krb5.keytab >> "$LOG_FILE" 2>&1 || die "Invalid keytab"
  select_keytab_host_principal /etc/krb5.keytab \
    || die "Kerberos keytab contains no host principal for ${FQDN} or ${HOSTNAME} (principal matching is case-insensitive)"

  if kinit -k -t /etc/krb5.keytab "$KEYTAB_HOST_PRINCIPAL"; then
    log "Kerberos authentication succeeded: ${KEYTAB_HOST_PRINCIPAL}"
    kdestroy || true
    return 0
  fi

  die "Kerberos keytab authentication failed for ${KEYTAB_HOST_PRINCIPAL}"
}

ldap_uri_host() {
  local uri="$1"
  local host

  host="${uri#ldap://}"
  host="${host#ldaps://}"
  host="${host%%/*}"
  if [[ "$host" == \[*\] ]]; then
    host="${host#[}"
    host="${host%%]*}"
  else
    host="${host%%:*}"
  fi

  printf '%s' "$host"
}

validate_ldap_uri_uses_fqdn() {
  local host

  host="$(ldap_uri_host "${URI}")"

  [[ -n "$host" ]] || die "LDAP URI is invalid: ${URI}"

  if [[ "$host" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || [[ "$host" == *":"* ]]; then
    die "LDAP URI must use FQDN, not IP address: ${URI}. IP-based Kerberos SPNs such as ldap/${host}@${REALM} are not supported."
  fi

  valid_join_domain "$host" || die "LDAP URI must contain a valid DNS name: ${URI}"
}

validate_ldap_gssapi_auth() {
  local failure_file failure_message
  failure_file="$(mktemp "${TMPDIR:-/tmp}/md-gssapi-error.XXXXXXXX")" \
    || die "Cannot create GSSAPI error file"
  if check_ldap_gssapi_auth "$failure_file"; then
    rm -f -- "$failure_file"
    return 0
  fi
  failure_message="$(cat "$failure_file")"
  rm -f -- "$failure_file"
  die "${failure_message:-LDAP GSSAPI validation failed; see ${LOG_FILE}}"
}

check_ldap_gssapi_auth() (
  local ldap_host ldap_port ldap_addresses work_dir
  # Credentials and temporary files belong to this subshell; only the caller
  # may stop its spinner and roll back the join.
  local failure_file="$1"
  local MD_JOIN_ROLLBACK_ACTIVE=0
  trap - ERR
  die() { printf '%s\n' "$*" > "$failure_file"; exit 1; }

  log "Checking LDAP GSSAPI authentication"
  validate_ldap_uri_uses_fqdn
  ldap_host="$(ldap_uri_host "$URI")"
  case "$URI" in
    "ldap://${ldap_host}"|"ldap://${ldap_host}:389") ldap_port=389 ;;
    *) die "Unsupported LDAP GSSAPI endpoint: ${URI}" ;;
  esac
  log "LDAP GSSAPI endpoint: ${URI}"
  log "LDAP hostname: ${ldap_host}; port: ${ldap_port}"
  log "Canonical controller: ${CONTROLLER_FQDN:-unknown}"
  log "API bootstrap: ${API_HOST:-unknown}; pinned API IPv4: ${API_RESOLVED_IP:-unknown}"
  ldap_addresses="$(getent ahostsv4 "$ldap_host" 2>/dev/null | awk '!seen[$1]++ {print $1}' || true)"
  [[ -n "$ldap_addresses" ]] || die "$(ui_text "LDAP DNS resolution failed: ${ldap_host}" "Не удалось разрешить DNS-имя LDAP-сервера: ${ldap_host}")"
  log "LDAP target IPv4: ${ldap_addresses//$'\n'/, }"
  have_cmd timeout || die "LDAP validation requires timeout"
  log "LDAP_TCP_CONNECT: ${ldap_host}:${ldap_port}"
  timeout 5 bash -c 'exec 3<>/dev/tcp/"$1"/"$2"' _ "$ldap_host" "$ldap_port" >> "$LOG_FILE" 2>&1 \
    || die "$(ui_text "Cannot connect to LDAP server ${ldap_host}:${ldap_port}" "Не удалось подключиться к LDAP-серверу ${ldap_host}:${ldap_port}")"
  log "LDAP_TCP_CONNECT: ok"

  work_dir="$(mktemp -d "${TMPDIR:-/tmp}/md-gssapi.XXXXXXXX")" || die "Cannot create GSSAPI validation directory"
  trap 'rm -rf -- "$work_dir"' EXIT
  export KRB5CCNAME="FILE:${work_dir}/ccache"
  if [[ "${MD_GSSAPI_DEBUG:-0}" == 1 ]]; then
    exec 9>> "$LOG_FILE"
    export KRB5_TRACE=/dev/fd/9
  fi

  if [[ -z "${KEYTAB_HOST_PRINCIPAL:-}" ]]; then
    select_keytab_host_principal /etc/krb5.keytab \
      || die "Kerberos GSSAPI initialization failed: no matching host principal in keytab"
  fi

  log "LDAP GSSAPI authid: ${KEYTAB_HOST_PRINCIPAL}"
  if ! timeout 30 kinit -k -t /etc/krb5.keytab "$KEYTAB_HOST_PRINCIPAL" >> "$LOG_FILE" 2>&1; then
    die "Kerberos GSSAPI initialization failed: ${KEYTAB_HOST_PRINCIPAL}"
  fi

  LDAP_SERVICE_PRINCIPAL="ldap/${ldap_host}@${REALM}"
  log "LDAP service principal: ${LDAP_SERVICE_PRINCIPAL}"
  have_cmd kvno || die "LDAP service principal validation requires kvno"
  timeout 30 kvno "$LDAP_SERVICE_PRINCIPAL" >> "$LOG_FILE" 2>&1 \
    || die "$(ui_text "Cannot obtain LDAP service ticket: ${LDAP_SERVICE_PRINCIPAL}. See ${LOG_FILE}" "Не удалось получить сервисный билет LDAP: ${LDAP_SERVICE_PRINCIPAL}. Подробности: ${LOG_FILE}")"
  log "LDAP service principal verified"
  log "LDAP canonicalization: SASL_NOCANON on; ldapwhoami -N; see krb5.conf for Kerberos settings"
  grep -E '^[[:space:]]*(rdns|dns_canonicalize_hostname)[[:space:]]*=' /etc/krb5.conf >> "$LOG_FILE" 2>&1 || true

  cat > "${work_dir}/ldap.conf" <<EOF
SASL_NOCANON on
URI ${URI}
BASE ${LDAP_BASE_DN}
EOF
  [[ -s "${work_dir}/ldap.conf" ]] || die "Cannot write LDAP client configuration"

  log "LDAP SASL mechanism: GSS-SPNEGO (required by MultiDirectory PAC extraction)"
  LDAPCONF="${work_dir}/ldap.conf" timeout 30 ldapwhoami -Q -N -Y GSS-SPNEGO -o nettimeout=5 -H "${URI}" >> "$LOG_FILE" 2>&1 \
    || die "$(ui_text "LDAP GSSAPI bind failed after TCP and service ticket validation. See ${LOG_FILE}" "Ошибка LDAP GSSAPI bind после успешных проверок TCP и сервисного билета. Подробности: ${LOG_FILE}")"

  log "LDAP GSSAPI authentication succeeded"

)

astra_parsec_sssd_package_list() {
  printf '%s\n' \
    libparsec-db-sssd3 \
    libparsec-mac-db-sssd3 \
    libparsec-mic-db-sssd3 \
    libparsec-aud-db-sssd3 \
    libparsec-cap-db-sssd3 \
    sssd-dbus
}

astra_parsec_sssd_packages_installed() {
  local package

  while IFS= read -r package; do
    [[ -n "$package" ]] || continue
    dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed" || return 1
  done < <(astra_parsec_sssd_package_list)
}

astra_parsec_core_installed() {
  dpkg-query -W -f='${Status}' libparsec-base3 2>/dev/null | grep -q "install ok installed"
}

diagnose_missing_astra_parsec_mswitch() {
  local file=/etc/parsec/mswitch.conf

  warn "PARSEC configuration file '${file}' was not found."
  warn "No supported alternative PARSEC switch configuration is documented for this Astra Linux release."

  if astra_parsec_core_installed; then
    warn "PARSEC core package 'libparsec-base3' is installed, but its switch configuration is absent."
    warn "Restore '${file}' using the Astra Linux package or supported domain-client configuration for this release."
  else
    warn "PARSEC core component is unavailable: package 'libparsec-base3' is not installed."
    warn "Install the Astra Linux SE PARSEC components for this release before enabling PARSEC/SSSD integration."
  fi

  warn "Skipping PARSEC-specific SSSD integration; standard SSSD domain integration will continue."
}

astra_parsec_mswitch_available() {
  local file=/etc/parsec/mswitch.conf

  if [[ ! -e "$file" ]]; then
    diagnose_missing_astra_parsec_mswitch
    return 1
  fi

  [[ -f "$file" ]] || die "Unsupported PARSEC configuration: ${file} is not a regular file"
  [[ -r "$file" ]] || die "PARSEC configuration is not readable: ${file}"
  [[ -w "$file" ]] || die "PARSEC configuration is not writable: ${file}"
}

install_astra_parsec_sssd_packages() {
  local package missing=()

  while IFS= read -r package; do
    [[ -n "$package" ]] || continue
    if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed"; then
      missing+=("$package")
    fi
  done < <(astra_parsec_sssd_package_list)

  if (( ${#missing[@]} == 0 )); then
    log "Astra SE PARSEC/SSSD packages are installed"
    return 0
  fi

  log "Installing Astra SE PARSEC/SSSD packages: ${missing[*]}"
  apt-get update >> "$LOG_FILE" 2>&1 || die "Failed to update package index before installing Astra SE PARSEC/SSSD packages"
  apt-get install -y "${missing[@]}" >> "$LOG_FILE" 2>&1 || die "Failed to install Astra SE PARSEC/SSSD packages"

  astra_parsec_sssd_packages_installed || die "Astra SE PARSEC/SSSD packages are still missing after installation"
}

write_astra_parsec_sssd_conf() {
  need_file "$ASTRA_PARSEC_SSSD_SRC"
  mkdir -p /etc/sssd
  chmod 700 /etc/sssd

  cp "$ASTRA_PARSEC_SSSD_SRC" /etc/sssd/sssd.conf
  apply_placeholders_to_file /etc/sssd/sssd.conf
  chown root:root /etc/sssd/sssd.conf
  chmod 600 /etc/sssd/sssd.conf
  md_track /etc/sssd/sssd.conf

  log "Astra SE SSSD configuration written: /etc/sssd/sssd.conf"
}

set_parsec_mswitch_db() {
  local db="$1"
  local source="$2"
  local file=/etc/parsec/mswitch.conf
  local tmp

  tmp="$(mktemp)"
  awk -v db="${db}" -v source="${source}" '
    BEGIN { changed=0 }
    $0 ~ "^[[:space:]]*" db ":" {
      if (changed == 0) {
        printf "%s: %s\n", db, source
      }
      changed=1
      next
    }
    { print }
    END {
      if (changed == 0) {
        printf "%s: %s\n", db, source
      }
    }
  ' "$file" > "$tmp" || {
    rm -f "$tmp"
    die "Failed to patch ${file}"
  }

  cat "$tmp" > "$file"
  rm -f "$tmp"
}

configure_astra_parsec_mswitch() {
  local file=/etc/parsec/mswitch.conf

  [[ -f "$file" ]] || die "PARSEC switch configuration disappeared during configuration: ${file}"

  md_backup_once "$file"

  set_parsec_mswitch_db mac sssd
  set_parsec_mswitch_db audit sssd
  set_parsec_mswitch_db mic sssd

  md_track "$file"
  log "Astra SE PARSEC mswitch configured: ${file}"
}

restart_astra_parsec_sssd_or_rollback() {
  sss_cache -E 2>/dev/null || true

  if systemctl restart sssd >> "$LOG_FILE" 2>&1; then
    log "SSSD restarted"
    return 0
  fi

  warn "SSSD restart failed after Astra SE PARSEC configuration"
  die "SSSD failed to start after Astra SE configuration; restoring the pre-join backup"
}

validate_astra_parsec_sssd_config_or_rollback() {
  validate_no_password_based_sssd_auth

  if have_cmd sssctl; then
    if sssctl config-check >> "$LOG_FILE" 2>&1; then
      ok "SSSD configuration validated"
      return 0
    fi

    die "Generated Astra SE SSSD configuration is invalid; restoring the pre-join backup"
  fi

  warn "sssctl not found, SSSD config validation skipped"
}

configure_astra_se_parsec_sssd() {
  is_astra_se || return 0

  info "Astra Linux SE detected: preserving existing SSSD snippets"
  log "Astra Linux SE detected: checking PARSEC/SSSD integration"

  if ! astra_parsec_mswitch_available; then
    return 0
  fi

  install_astra_parsec_sssd_packages

  info "Backing up Astra SE configuration"
  md_backup_once /etc/sssd/sssd.conf
  md_backup_once /etc/sssd/conf.d
  md_backup_once /etc/parsec/mswitch.conf
  ok "Astra SE configuration backup completed"

  info "Applying Astra SE SSSD/PARSEC configuration"
  write_astra_parsec_sssd_conf
  validate_astra_parsec_sssd_config_or_rollback

  configure_astra_parsec_mswitch
  restart_astra_parsec_sssd_or_rollback
  ok "Astra SE configuration completed"
}
