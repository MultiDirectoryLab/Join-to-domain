valid_hostname() {
  local h="$1"

  # The short DNS hostname is also used as the NetBIOS computer name.
  [[ ${#h} -ge 1 && ${#h} -le 15 ]] || return 1
  [[ "$h" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || return 1
  [[ "$h" =~ [a-z] ]]
}

backup_alt_hostname_state() {
  local state="${MD_BACKUP_DIR}/alt-hostname.env" runtime nm_hostname="" tmp

  is_altlinux || return 0
  [[ ! -f "$state" ]] || return 0
  [[ -d "$MD_BACKUP_DIR" && -f "$MD_MANIFEST" ]] || return 1
  runtime="$(hostname)" || return 1
  [[ -n "$runtime" ]] || return 1
  if have_cmd nmcli && LC_ALL=C nmcli -t -f RUNNING general 2>/dev/null | grep -qx running; then
    nm_hostname="$(LC_ALL=C nmcli general hostname)" || return 1
    [[ -n "$nm_hostname" ]] || return 1
  fi
  tmp="$(mktemp "${state}.XXXXXX")" || return 1
  {
    write_join_state_var ALT_RUNTIME_HOSTNAME "$runtime"
    write_join_state_var ALT_NM_HOSTNAME "$nm_hostname"
  } > "$tmp" || { rm -f "$tmp"; return 1; }
  chmod 600 "$tmp" || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$state" || { rm -f "$tmp"; return 1; }
}

restore_alt_hostname_state() {
  local state="${MD_BACKUP_DIR}/alt-hostname.env"
  local ALT_RUNTIME_HOSTNAME="" ALT_NM_HOSTNAME="" restored_hostname

  is_altlinux || return 0
  if [[ -f "$state" ]]; then
    # Only our root-owned, shell-quoted transaction metadata is sourced.
    # shellcheck disable=SC1090
    . "$state"
  else
    # Backups created before hostname metadata was introduced still preserve
    # the original static file. Synchronize NM with that restored hostname.
    md_is_tracked /etc/hostname && [[ -s /etc/hostname ]] || return 0
    IFS= read -r ALT_RUNTIME_HOSTNAME < /etc/hostname || return 1
    if have_cmd nmcli && LC_ALL=C nmcli -t -f RUNNING general 2>/dev/null | grep -qx running; then
      ALT_NM_HOSTNAME="$ALT_RUNTIME_HOSTNAME"
    fi
  fi
  [[ -n "$ALT_RUNTIME_HOSTNAME" ]] || return 1
  if [[ -n "$ALT_NM_HOSTNAME" ]]; then
    have_cmd nmcli || return 1
    # This updates NetworkManager's global hostname, not a read-only profile.
    # hostnamectl alone leaves its cached FQDN and generated DNS search suffix.
    LC_ALL=C nmcli general hostname "$ALT_NM_HOSTNAME" || return 1
    [[ "$(LC_ALL=C nmcli general hostname)" == "$ALT_NM_HOSTNAME" ]] || return 1
  fi
  if md_is_tracked /etc/hostname && [[ -s /etc/hostname ]]; then
    IFS= read -r restored_hostname < /etc/hostname || return 1
    if have_cmd hostnamectl; then
      hostnamectl set-hostname "$restored_hostname" || return 1
    fi
  fi
  hostname "$ALT_RUNTIME_HOSTNAME" || return 1
  [[ "$(hostname)" == "$ALT_RUNTIME_HOSTNAME" ]] || return 1
  log "Original ALT runtime and NetworkManager hostnames restored"
}

apply_hostname() {
  local new_short="$1"

  valid_hostname "$new_short" \
    || die "Invalid computer name: ${new_short}. Use 1-15 letters, digits or hyphens; the name must contain a letter."

  HOSTNAME="$new_short"
  FQDN="${HOSTNAME}.${DOMAIN}"

  log "Renaming host: ${HOSTNAME} (${FQDN})"

  backup_alt_hostname_state || die "Failed to save original ALT hostname state"
  md_backup_once /etc/hostname
  md_backup_once /etc/hosts

  if have_cmd hostnamectl; then
    hostnamectl set-hostname "$FQDN"
  else
    echo "$FQDN" > /etc/hostname
    hostname "$FQDN" || true
  fi

  if [[ -f /etc/hosts ]]; then
    if grep -qE '^\s*127\.0\.1\.1\s+' /etc/hosts; then
      sed -i -E "s/^\s*127\.0\.1\.1\s+.*/127.0.1.1\t${FQDN} ${HOSTNAME}/" /etc/hosts
    else
      echo -e "127.0.1.1\t${FQDN} ${HOSTNAME}" >> /etc/hosts
    fi
  fi

  md_track /etc/hostname
  md_track /etc/hosts
}

prompt_change_hostname() {
  local actual_current current default_name choice new_name current_is_valid=1

  actual_current="$(hostname -s | tr '[:upper:]' '[:lower:]')"
  current="$actual_current"
  if [[ -n "${MD_SWITCH_HOSTNAME:-}" ]]; then
    valid_hostname "$MD_SWITCH_HOSTNAME" || die "Invalid preserved hostname: ${MD_SWITCH_HOSTNAME}"
    current="$MD_SWITCH_HOSTNAME"
    log "Preserving computer name across domain switch: ${current}"
  fi
  default_name="$current"
  if [[ -n "${SAVED_HOSTNAME:-}" ]]; then
    default_name="$SAVED_HOSTNAME"
  fi

  if ! valid_hostname "$current"; then
    current_is_valid=0
    warn "$(ui_text "The current computer name is not NetBIOS-compatible and must be changed (use 1-15 letters, digits or hyphens; include at least one letter)." "Текущее имя компьютера несовместимо с NetBIOS и должно быть изменено (используйте 1–15 латинских букв, цифр или дефисов; имя должно содержать хотя бы одну букву).")"
  fi

  if env_has_key HOSTNAME; then
    new_name="$(echo "${HOSTNAME:-}" | tr '[:upper:]' '[:lower:]')"
    [[ -n "$new_name" ]] || die "HOSTNAME is empty in environment"

    if ! valid_hostname "$new_name"; then
      die "Invalid HOSTNAME in environment. Use 1-15 lowercase letters, digits or hyphens; the name must contain a letter."
    fi

    if [[ "$new_name" == "$current" ]]; then
      log "Using current short hostname from environment and applying the new domain suffix: ${current}.${DOMAIN}"
      apply_hostname "$current"
      unset MD_SWITCH_HOSTNAME
      return 0
    fi

    log "Using hostname from environment: ${new_name}"
    apply_hostname "$new_name"
    unset MD_SWITCH_HOSTNAME
    return 0
  fi

  if [[ "$current_is_valid" -eq 1 ]]; then
    tty_echo "${YELLOW}$(ui_text "Change PC name?" "Изменить имя компьютера?")${NC}"
    tty_echo "1. $(ui_text "No" "Нет") (${current})"
    tty_echo "2. $(ui_text "Yes" "Да")"
  fi

  while true; do
    if [[ "$current_is_valid" -eq 1 ]]; then
      read_tty choice "$(ui_text "Select (1/2) [1]:" "Выберите (1/2) [1]:")"
      choice="${choice:-1}"
    else
      choice=2
    fi

    case "$choice" in
      1)
        # Keep the short computer name, but always apply the detected domain
        # suffix to the system hostname. Otherwise hostnamectl and new shells
        # continue to report the previous/short-only hostname after Join.
        apply_hostname "$current"
        unset MD_SWITCH_HOSTNAME
        return 0
        ;;
      2)
        while true; do
          read_tty new_name "$(ui_text "Enter new PC name [${default_name}]:" "Введите новое имя компьютера [${default_name}]:")"
          new_name="${new_name:-$default_name}"
          new_name="$(echo "$new_name" | tr '[:upper:]' '[:lower:]')"

          if valid_hostname "$new_name"; then
            apply_hostname "$new_name"
            unset MD_SWITCH_HOSTNAME
            return 0
          fi

          warn "$(ui_text "Invalid computer name. Use 1-15 lowercase letters, digits or hyphens; the name must contain a letter." "Некорректное имя компьютера. Используйте 1–15 строчных латинских букв, цифр или дефисов; имя должно содержать хотя бы одну букву.")"
        done
        ;;
      *)
        warn "$(ui_text "Enter 1 or 2." "Введите 1 или 2.")"
        ;;
    esac
  done
}

detect_default_iface() {
  ip route show default 2>/dev/null | awk '{print $5; exit}'
}

dns_route_iface() {
  local iface
  iface="$(ip -4 route get "$1" 2>/dev/null |
    awk '{for (i=1; i<NF; i++) if ($i=="dev") {print $(i+1); exit}}')" || :
  printf '%s\n' "${iface:-$(detect_default_iface)}"
}

ordered_dns_servers() {
  printf '%s\n' "$@" | tr ',' ' ' |
    awk '{for (i=1; i<=NF; i++) if (!seen[$i]++) {printf "%s%s", sep, $i; sep=" "}} END {print ""}'
}

networkmanager_dns_uuid() {
  have_cmd nmcli || return 1
  LC_ALL=C nmcli -t -f UUID,DEVICE connection show --active 2>/dev/null |
    awk -F: -v dev="$1" '$2 == dev {print $1; exit}'
}

configure_dns_systemd_resolved() {
  local ns="$1"
  local resolved_dir="/etc/systemd/resolved.conf.d"
  local resolved_file="${resolved_dir}/MultiDirectory.conf"
  local resolv_target existing

  have_cmd systemctl || return 1
  systemctl list-unit-files systemd-resolved.service >/dev/null 2>&1 || return 1

  # Merely having systemd-resolved installed does not mean that libc uses it.
  # In particular, NetworkManager commonly owns a regular /etc/resolv.conf.
  # Do not report success unless the system resolver is actually connected to
  # one of systemd-resolved's resolv.conf files.
  resolv_target="$(readlink -f /etc/resolv.conf 2>/dev/null || true)"
  case "$resolv_target" in
    /run/systemd/resolve/resolv.conf|/run/systemd/resolve/stub-resolv.conf)
      ;;
    *)
      log "systemd-resolved is installed but does not manage /etc/resolv.conf; skipping"
      return 1
      ;;
  esac

  existing="$(LC_ALL=C resolvectl dns)" || return 1
  existing="$(sed -n 's/^Global:[[:space:]]*//p' <<< "$existing")"
  [[ -n "${2:-}" ]] || ns="$(ordered_dns_servers "$ns" "$existing")"
  mkdir -p "$resolved_dir" || return 1
  md_backup_once "$resolved_file" || return 1

  cat > "$resolved_file" <<EOF
[Resolve]
DNS=
DNS=${ns}
EOF

  chmod 0644 "$resolved_file"
  md_track "$resolved_file"

  systemctl restart systemd-resolved.service || return 1

  log "resolv.conf is managed by systemd-resolved via ${resolv_target}"
  log "Persistent DNS configured via systemd-resolved: ${ns}"
  return 0
}

configure_dns_networkmanager() {
  local nm_dns="$1" iface="$2" conn_uuid="$3"
  local previous_dns previous_ignore_auto_dns
  local previous_dns_priority previous_ipv6_ignore_auto_dns
  local applied_dns state_file
  previous_dns="$(LC_ALL=C nmcli -g ipv4.dns connection show uuid "$conn_uuid")" || return 1

  state_file="${MD_OPERATION_NM_DNS_STATE:-$MD_NM_DNS_STATE}"
  if [[ -f "$MD_NM_DNS_STATE" ]] &&
    ! grep -Fxq "$(write_join_state_var CONNECTION_UUID "$conn_uuid")" "$MD_NM_DNS_STATE"; then
    warn "The original DNS snapshot belongs to another NetworkManager connection"
    return 1
  fi
  if [[ ! -f "$state_file" ]]; then
    previous_ignore_auto_dns="$(LC_ALL=C nmcli -g ipv4.ignore-auto-dns connection show uuid "$conn_uuid" 2>/dev/null | head -n1)"
    previous_dns_priority="$(LC_ALL=C nmcli -g ipv4.dns-priority connection show uuid "$conn_uuid" 2>/dev/null | head -n1)"
    previous_ipv6_ignore_auto_dns="$(LC_ALL=C nmcli -g ipv6.ignore-auto-dns connection show uuid "$conn_uuid" 2>/dev/null | head -n1)"

    {
      write_join_state_var CONNECTION_UUID "$conn_uuid"
      write_join_state_var IPV4_DNS "$previous_dns"
      write_join_state_var IPV4_IGNORE_AUTO_DNS "${previous_ignore_auto_dns:-no}"
      write_join_state_var IPV4_DNS_PRIORITY "${previous_dns_priority:-0}"
      write_join_state_var IPV6_IGNORE_AUTO_DNS "${previous_ipv6_ignore_auto_dns:-no}"
    } > "$state_file" || return 1
    chmod 600 "$state_file" || return 1
    if [[ "$state_file" != "$MD_NM_DNS_STATE" && ! -f "$MD_NM_DNS_STATE" ]]; then
      cp -p -- "$state_file" "$MD_NM_DNS_STATE" || return 1
    fi
    log "Saved NetworkManager DNS state for connection ${conn_uuid}"
  fi

  [[ -n "${4:-}" ]] || nm_dns="$(ordered_dns_servers "$nm_dns" "$previous_dns")"
  LC_ALL=C nmcli connection modify uuid "$conn_uuid" ipv4.dns "$nm_dns" || return 1
  LC_ALL=C nmcli device reapply "$iface" >/dev/null 2>&1 || return 1

  applied_dns="$(LC_ALL=C nmcli -g IP4.DNS device show "$iface" 2>/dev/null | paste -sd' ' -)"
  log "Active NetworkManager DNS on ${iface}: ${applied_dns:-not reported}"

  if have_cmd resolvectl; then
    resolvectl flush-caches >/dev/null 2>&1 || true
  elif have_cmd systemd-resolve; then
    systemd-resolve --flush-caches >/dev/null 2>&1 || true
  fi

  log "NetworkManager DNS value: ${nm_dns}"
  log "Persistent DNS configured via NetworkManager connection UUID ${conn_uuid}: ${nm_dns}"
  return 0
}

restore_networkmanager_dns_state() {
  local CONNECTION_UUID=""
  local IPV4_DNS=""
  local IPV4_IGNORE_AUTO_DNS="no"
  local IPV4_DNS_PRIORITY="0"
  local IPV6_IGNORE_AUTO_DNS="no"
  local state_file="${1:-${MD_OPERATION_NM_DNS_STATE:-$MD_NM_DNS_STATE}}"

  [[ -f "$state_file" ]] || return 0
  have_cmd nmcli || {
    warn "Cannot restore NetworkManager DNS state: nmcli is unavailable"
    return 1
  }

  # The file is generated by write_join_state_var in a root-only state directory.
  # shellcheck disable=SC1090
  . "$state_file"

  [[ -n "$CONNECTION_UUID" ]] || {
    warn "Cannot restore NetworkManager DNS state: connection UUID is missing"
    return 1
  }

  LC_ALL=C nmcli connection modify uuid "$CONNECTION_UUID" \
    ipv4.dns "$IPV4_DNS" \
    ipv4.ignore-auto-dns "$IPV4_IGNORE_AUTO_DNS" \
    ipv4.dns-priority "$IPV4_DNS_PRIORITY" \
    ipv6.ignore-auto-dns "$IPV6_IGNORE_AUTO_DNS" \
    || {
      warn "Failed to restore NetworkManager DNS state for ${CONNECTION_UUID}"
      return 1
    }

  LC_ALL=C nmcli connection up uuid "$CONNECTION_UUID" >/dev/null 2>&1 || {
    warn "Failed to activate the restored NetworkManager connection ${CONNECTION_UUID}"
    return 1
  }
  rm -f "$state_file"
  log "Restored NetworkManager DNS state for connection ${CONNECTION_UUID}"
  info "$(ui_text "Original NetworkManager DNS settings were restored" "Исходные настройки DNS NetworkManager восстановлены")"
}

configure_dns_static_resolv_conf() {
  local ns="$1"
  local tmp_file

  if [[ -L /etc/resolv.conf ]]; then
    warn "/etc/resolv.conf is a symlink; direct update skipped to avoid breaking managed resolver configuration"
    return 1
  fi

  md_backup_once /etc/resolv.conf

  touch /etc/resolv.conf
  tmp_file="$(mktemp /etc/resolv.conf.multidirectory.XXXXXX)"

  if ! awk -v md_servers="$ns" -v replace="${2:-}" '
    BEGIN {
      count = split(md_servers, servers, /[[:space:]]+/)
      for (i = 1; i <= count; i++) {
        if (servers[i] != "") {
          md[servers[i]] = 1
          print "nameserver " servers[i]
        }
      }
    }
    /^[[:space:]]*nameserver[[:space:]]+/ {
      if (replace != "" || $2 in md) next
    }
    { print }
  ' /etc/resolv.conf >"$tmp_file"; then
    rm -f "$tmp_file"
    return 1
  fi

  chmod 0644 "$tmp_file"
  if ! mv -f "$tmp_file" /etc/resolv.conf; then
    rm -f "$tmp_file"
    return 1
  fi

  md_track /etc/resolv.conf

  log "MultiDirectory DNS placed first in static /etc/resolv.conf: ${ns}"
}

alt_dns_ifaces_dir() {
  printf '%s\n' "${MD_ALT_IFACES_DIR:-/etc/net/ifaces}"
}

alt_dns_source_exists() {
  local sources
  sources="$(resolvconf -i)" || return 1
  printf '%s\n' "$sources" | tr '[:space:]' '\n' | grep -Fxq "$1"
}

alt_dns_runtime_content() {
  local content
  content="$(resolvconf -l "$1")" || return 1
  # openresolv prints a source header and removes empty lines when listing.
  printf '%s\n' "$content" | sed '/^# resolv.conf from /d; /^$/d'
}

configure_alt_dns_boot_service() {
  local iface="$1" file="$2" snapshot="$3" unit unit_file binary enabled active tmp

  # NM can expose an etcnet profile read-only while etcnet itself is disabled.
  # Register our runtime source at boot without changing interface ownership.
  grep -Eq "^[[:space:]]*(DISABLED|NM_CONTROLLED)=[\"']?[Yy][Ee][Ss]" "$(dirname "$file")/options" 2>/dev/null || return 0
  have_cmd systemctl || return 1
  binary="$(find_executable resolvconf)" || return 1
  [[ "$binary" == /* ]] || return 1
  unit="multidirectory-dns-${iface}.service"
  unit_file="${MD_ALT_DNS_UNIT_DIR:-/etc/systemd/system}/${unit}"
  md_backup_once "$unit_file"
  if [[ ! -f "$snapshot/service.enabled" ]]; then
    enabled="$(systemctl is-enabled "$unit" 2>/dev/null || true)"
    active="$(systemctl is-active "$unit" 2>/dev/null || true)"
    case "$enabled" in masked|masked-runtime) warn "ALT DNS boot unit is masked: ${unit}"; return 1 ;; esac
    printf '%s\n' "${enabled:-not-found}" > "$snapshot/service.enabled" || return 1
    printf '%s\n' "${active:-inactive}" > "$snapshot/service.active" || return 1
    chmod 600 "$snapshot/service.enabled" "$snapshot/service.active" || return 1
  fi
  mkdir -p "$(dirname "$unit_file")" || return 1
  tmp="$(mktemp "${unit_file}.XXXXXX")" || return 1
  cat > "$tmp" <<EOF
[Unit]
Description=MultiDirectory DNS source for ${iface}
Wants=network-online.target
After=NetworkManager.service network-online.target
Before=sssd.service

[Service]
Type=oneshot
RemainAfterExit=yes
StandardInput=file:${file}
ExecStart=${binary} -x -a ${iface}.multidirectory
ExecStop=${binary} -f -d ${iface}.multidirectory

[Install]
WantedBy=multi-user.target
EOF
  chmod 0644 "$tmp" || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$unit_file" || { rm -f "$tmp"; return 1; }
  systemctl daemon-reload || return 1
  systemctl --quiet enable "$unit" || return 1
  log "ALT DNS source will be restored at boot by ${unit} (NM-controlled interface)"
}

configure_dns_alt_etcnet() {
  local ns="$1" iface file source snapshot tmp existing=0 runtime input

  have_cmd resolvconf || { warn "ALT etcnet DNS requires resolvconf"; return 1; }
  iface="${2:-$(detect_default_iface)}"
  [[ "$iface" =~ ^[A-Za-z0-9_-][A-Za-z0-9_.:-]*$ ]] || {
    warn "Cannot determine a safe active interface for ALT etcnet DNS"
    return 1
  }
  file="$(alt_dns_ifaces_dir)/${iface}/resolv.conf"
  [[ -d "$(dirname "$file")" && ! -L "$file" ]] || {
    warn "ALT etcnet interface directory is missing or resolv.conf is a symlink: ${file}"
    return 1
  }
  source="${iface}.multidirectory"
  snapshot="${MD_BACKUP_DIR}/alt-dns/${iface}"
  # DNS can fail before apply_hostname is reached. Preserve the original NM
  # hostname now so such a rollback also keeps a pre-existing transient name.
  backup_alt_hostname_state || return 1
  md_backup_once "$file"
  if [[ ! -f "$snapshot/runtime.existed" ]]; then
    mkdir -p "$snapshot" || return 1
    chmod 700 "${MD_BACKUP_DIR}/alt-dns" "$snapshot" || return 1
    runtime="$(resolvconf -i)" || return 1
    if printf '%s\n' "$runtime" | tr '[:space:]' '\n' | grep -Fxq "$source"; then
      alt_dns_runtime_content "$source" > "$snapshot/runtime.conf" || return 1
      existing=1
    fi
    # Publish only after the original runtime content was saved successfully.
    printf '%s\n' "$existing" > "$snapshot/runtime.existed" || return 1
    chmod 600 "$snapshot"/* || return 1
  fi

  tmp="$(mktemp "${file}.multidirectory.XXXXXX")" || return 1
  input=/dev/null
  [[ ! -f "$file" ]] || input="$file"
  if ! awk -v servers="$ns" -v replace="${3:-}" '
    BEGIN {
      count = split(servers, values, /[[:space:]]+/)
      for (i = 1; i <= count; i++) if (values[i] != "") {
        md[values[i]] = 1; print "nameserver " values[i]
      }
    }
    /^[[:space:]]*nameserver[[:space:]]+/ { if (replace != "" || $2 in md) next }
    { print }
  ' "$input" > "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  if [[ -f "$file" ]]; then
    cp --attributes-only --preserve=all -- "$file" "$tmp" || { rm -f "$tmp"; return 1; }
  else
    chmod 0644 "$tmp" || { rm -f "$tmp"; return 1; }
  fi
  mv -f -- "$tmp" "$file" || { rm -f "$tmp"; return 1; }

  # Repeated Join calls replace the same key; unchanged content needs no add.
  runtime="$(alt_dns_runtime_content "$source" 2>/dev/null || true)"
  if [[ "$runtime" != "$(sed '/^$/d' "$file")" ]]; then
    resolvconf -x -a "$source" < "$file" || return 1
  fi
  alt_dns_source_exists "$source" || return 1
  runtime="$(alt_dns_runtime_content "$source")" || return 1
  [[ "$runtime" == "$(sed '/^$/d' "$file")" ]] || return 1
  configure_alt_dns_boot_service "$iface" "$file" "$snapshot" || return 1
  log "Persistent ALT etcnet DNS configured on ${iface}; runtime source ${source}: ${ns}"
}

validate_alt_dns_backup() {
  local snapshot iface existed file key
  [[ -d "${MD_BACKUP_DIR}/alt-dns" ]] || return 0
  for snapshot in "${MD_BACKUP_DIR}/alt-dns/"*; do
    [[ -d "$snapshot" ]] || continue
    iface="${snapshot##*/}"
    [[ "$iface" =~ ^[A-Za-z0-9_-][A-Za-z0-9_.:-]*$ ]] || return 1
    existed="$(cat "$snapshot/runtime.existed")" || return 1
    case "$existed" in 0) ;; 1) [[ -f "$snapshot/runtime.conf" ]] || return 1 ;; *) return 1 ;; esac
    file="$(alt_dns_ifaces_dir)/${iface}/resolv.conf"
    key="$(backup_key "$file")"
    grep -q "^${key}_PATH=" "$MD_MANIFEST" || return 1
    if [[ -f "$snapshot/service.enabled" ]]; then
      [[ -f "$snapshot/service.active" ]] || return 1
      file="${MD_ALT_DNS_UNIT_DIR:-/etc/systemd/system}/multidirectory-dns-${iface}.service"
      key="$(backup_key "$file")"
      grep -q "^${key}_PATH=" "$MD_MANIFEST" || return 1
    fi
  done
}

remove_alt_dns_runtime_sources() {
  local snapshot iface source unit_file
  [[ -d "${MD_BACKUP_DIR}/alt-dns" ]] || return 0
  validate_alt_dns_backup || return 1
  have_cmd resolvconf || { warn "Cannot restore ALT DNS: resolvconf is unavailable"; return 1; }
  for snapshot in "${MD_BACKUP_DIR}/alt-dns/"*; do
    [[ -d "$snapshot" ]] || continue
    iface="${snapshot##*/}"
    [[ "$iface" =~ ^[A-Za-z0-9_-][A-Za-z0-9_.:-]*$ ]] || return 1
    [[ -f "$snapshot/runtime.existed" ]] || return 1
    source="${iface}.multidirectory"
    if [[ -f "$snapshot/service.enabled" ]]; then
      have_cmd systemctl || return 1
      unit_file="${MD_ALT_DNS_UNIT_DIR:-/etc/systemd/system}/multidirectory-dns-${iface}.service"
      if [[ -f "$unit_file" || -L "$unit_file" ]]; then
        systemctl stop "multidirectory-dns-${iface}.service" || return 1
        systemctl --quiet disable "multidirectory-dns-${iface}.service" || return 1
      fi
    fi
    # -f makes recovery repeatable if a previous attempt already deleted it.
    resolvconf -f -d "$source" || return 1
  done
}

restore_alt_dns_runtime_sources() {
  local snapshot iface source existed file key original expected enabled active unit
  [[ -d "${MD_BACKUP_DIR}/alt-dns" ]] || return 0
  for snapshot in "${MD_BACKUP_DIR}/alt-dns/"*; do
    [[ -d "$snapshot" ]] || continue
    iface="${snapshot##*/}"
    source="${iface}.multidirectory"
    existed="$(cat "$snapshot/runtime.existed")" || return 1
    case "$existed" in
      1)
        [[ -f "$snapshot/runtime.conf" ]] || return 1
        resolvconf -x -a "$source" < "$snapshot/runtime.conf" || return 1
        expected="$(alt_dns_runtime_content "$source")" || return 1
        [[ "$expected" == "$(cat "$snapshot/runtime.conf")" ]] || return 1
        ;;
      0)
        expected="$(resolvconf -i)" || return 1
        if printf '%s\n' "$expected" | tr '[:space:]' '\n' | grep -Fxq "$source"; then return 1; fi
        ;;
      *) return 1 ;;
    esac
    file="$(alt_dns_ifaces_dir)/${iface}/resolv.conf"
    key="$(backup_key "$file")"
    original="${MD_BACKUP_DIR}/files/${file#/}"
    if grep -q "^${key}_EXISTED=1$" "$MD_MANIFEST"; then
      cmp -s -- "$original" "$file" || return 1
      [[ "$(stat -c '%a:%u:%g' "$original")" == "$(stat -c '%a:%u:%g' "$file")" ]] || return 1
    else
      [[ ! -e "$file" && ! -L "$file" ]] || return 1
    fi
    if [[ -f "$snapshot/service.enabled" ]]; then
      unit="multidirectory-dns-${iface}.service"
      enabled="$(cat "$snapshot/service.enabled")" || return 1
      active="$(cat "$snapshot/service.active")" || return 1
      systemctl daemon-reload || return 1
      case "$enabled" in
        enabled) systemctl --quiet enable "$unit" || return 1 ;;
        enabled-runtime) systemctl --quiet enable --runtime "$unit" || return 1 ;;
        disabled|not-found|static|indirect) ;;
        *) warn "Unsupported previous ALT DNS unit state: ${enabled}"; return 1 ;;
      esac
      if [[ "$active" == active ]]; then
        systemctl start "$unit" || return 1
        systemctl is-active --quiet "$unit" || return 1
      fi
    fi
  done
  resolvconf -u || return 1
  log "Original ALT etcnet DNS and runtime sources restored"
}

configure_dns_netplan() {
  local ns="$1" id="$2" kind key config file tmp effective
  [[ "$id" =~ ^[A-Za-z0-9_-]+$ ]] || return 1
  for kind in ethernets wifis bonds bridges vlans tunnels vrfs dummy-devices; do
    config="$(netplan get "${kind}.${id}" 2>/dev/null)" || continue
    [[ -n "$config" && "$config" != null ]] && break
  done
  [[ -n "$config" && "$config" != null ]] || return 1
  key="${kind}.${id}.nameservers.addresses"
  file="${MD_NETPLAN_DIR:-/etc/netplan}/00-multidirectory-dns.yaml"
  [[ ! -L "$file" ]] || return 1
  if [[ -e "$file" ]] && ! grep -Fxq '# Managed by MULTIDIRECTORY DNS' "$file"; then return 1; fi
  md_backup_once "$file" || return 1
  tmp="$(mktemp "${file}.XXXXXX")" || return 1
  if ! printf '# Managed by MULTIDIRECTORY DNS\nnetwork:\n  version: 2\n  %s:\n    "%s":\n      nameservers:\n        addresses: [%s]\n' \
    "$kind" "$id" "${ns// /, }" > "$tmp" || ! mv -fT -- "$tmp" "$file"; then
    rm -f -- "$tmp"
    return 1
  fi
  # Netplan concatenates arrays in filename order. Check the effective order
  # before applying in case an administrator has an earlier configuration.
  effective="$(netplan get "$key" | awk '/^- / {gsub(/["\047]/, "", $2); printf "%s ", $2}')" || return 1
  [[ "$effective" == "$ns "* ]] || return 1
  netplan apply
}

configure_dns_networkd() {
  local ns="$1" iface="$2" config="$3" existing file tmp
  [[ "$config" =~ ^[A-Za-z0-9_.-]+\.network$ ]] || return 1
  existing="$(LC_ALL=C resolvectl dns "$iface")" || return 1
  [[ -n "${4:-}" ]] || ns="$(ordered_dns_servers "$ns" "${existing#*:}")"
  file="/etc/systemd/network/${config}.d/00-multidirectory-dns.conf"
  [[ ! -L "$file" ]] || return 1
  if [[ -e "$file" ]] && ! grep -Fxq '# Managed by MULTIDIRECTORY DNS' "$file"; then return 1; fi
  md_backup_once "$file" || return 1
  mkdir -p -- "${file%/*}" || return 1
  tmp="$(mktemp "${file}.XXXXXX")" || return 1
  if ! printf '# Managed by MULTIDIRECTORY DNS\n[Network]\nDNS=\nDNS=%s\n' "$ns" > "$tmp" ||
    ! chmod 644 "$tmp" || ! mv -fT -- "$tmp" "$file"; then
    rm -f -- "$tmp"
    return 1
  fi
  networkctl reload && networkctl reconfigure "$iface"
}

apply_domain_dns() {
  local ns="$1" mode="${2:-}" iface conn_uuid mapping network_file
  iface="$(dns_route_iface "${ns%% *}")"

  # ALT etcnet profiles exposed by NetworkManager may be read-only. A failed
  # etcnet update is an error, not permission to overwrite the system resolver.
  if is_altlinux && [[ -d "$(alt_dns_ifaces_dir)" ]]; then
    configure_dns_alt_etcnet "$ns" "$iface" "$mode"
    return $?
  fi

  if [[ -n "$iface" ]] && have_cmd netplan; then
    mapping="$(LC_ALL=C netplan generate --mapping "$iface" 2>/dev/null)" || :
    if [[ "$mapping" =~ ^id=([^,]+),[[:space:]]backend= ]]; then
      configure_dns_netplan "$ns" "${BASH_REMATCH[1]}"
      return $?
    fi
  fi

  conn_uuid="$(networkmanager_dns_uuid "$iface")" || :
  if [[ -n "$iface" && -n "$conn_uuid" ]]; then
    configure_dns_networkmanager "$ns" "$iface" "$conn_uuid" "$mode"
    return $?
  fi

  if [[ -n "$iface" ]] && have_cmd networkctl; then
    network_file="$(LC_ALL=C networkctl --no-pager status "$iface" 2>/dev/null |
      awk '$1=="Network" && $2=="File:" && $3 ~ /^\// { print $3; exit }')" || :
    if [[ -n "$network_file" ]]; then
      # Generated Netplan definitions must be changed through Netplan.
      [[ "${network_file##*/}" != 10-netplan-* ]] || return 1
      configure_dns_networkd "$ns" "$iface" "${network_file##*/}" "$mode"
      return $?
    fi
  fi

  case "$(readlink -f /etc/resolv.conf)" in
    /run/systemd/resolve/*)
      configure_dns_systemd_resolved "$ns" "$mode"
      return $?
      ;;
  esac
  if grep -Eiq 'generated by|managed by|do not edit' /etc/resolv.conf 2>/dev/null; then
    # Astra LXC can copy this header into a static resolver file.
    if [[ ! -f /etc/resolv.conf || -L /etc/resolv.conf ]] ||
      ! have_cmd systemctl || systemctl is-active --quiet NetworkManager.service ||
      grep -ivx '# Generated by NetworkManager' /etc/resolv.conf |
        grep -Ei 'generated by|managed by|do not edit' >/dev/null; then
      warn "The owner of /etc/resolv.conf could not be identified"
      return 1
    fi
  fi

  configure_dns_static_resolv_conf "$ns" "$mode"
}

md_set_resolv_first() {
  local ns="$1" domain="${2:-}" mode="${3:-}" attempt dns_server
  local -a dns_servers
  if [[ -z "$mode" && -n "$domain" ]] && check_domain_srv "$domain"; then
    log "System DNS already resolves LDAP and Kerberos SRV for ${domain}; DNS unchanged"
    return 0
  fi
  if [[ -n "$domain" ]]; then
    read -r -a dns_servers <<< "$ns"
    for dns_server in "${dns_servers[@]}"; do
      check_domain_srv "$domain" "$dns_server" || return 2
    done
  fi
  apply_domain_dns "$ns" "$mode" || return 1
  if [[ "$mode" == bootstrap ]]; then
    MD_BOOTSTRAP_DNS="$ns"
  fi
  if have_cmd resolvectl; then resolvectl flush-caches >/dev/null 2>&1 || true; fi
  [[ -z "$domain" ]] && return 0
  check_domain_srv "$domain" && return 0
  # resolved can retain the old server after NetworkManager updates its list.
  # Flushing cached answers does not reset the current server for the link.
  case "$(readlink -f /etc/resolv.conf)" in
    /run/systemd/resolve/*)
      log "Restarting systemd-resolved to select from the updated DNS list"
      systemctl restart systemd-resolved.service || return 1
      ;;
  esac
  # NetworkManager can return from reapply before rewriting resolv.conf.
  for attempt in 1 2 3; do
    sleep 1
    check_domain_srv "$domain" && return 0
  done
  return 1
}

valid_ipv4_address() {
  local ip="$1"
  local IFS=.
  local octets octet

  [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
  read -r -a octets <<< "$ip"
  [[ "${#octets[@]}" -eq 4 ]] || return 1

  for octet in "${octets[@]}"; do
    [[ "$octet" =~ ^[0-9]+$ ]] || return 1
    (( 10#$octet >= 0 && 10#$octet <= 255 )) || return 1
  done

  return 0
}

MAX_DNS_SERVERS=3

normalize_dns_servers() {
  local raw="$1"
  local cleaned
  local -a parts
  local item normalized=""

  cleaned="$(sanitize_input "$raw")"
  validate_utf8_input "$cleaned" || return 1

  [[ -n "$cleaned" ]] || return 1
  [[ "$cleaned" != *, ]] || return 1
  [[ "$cleaned" != ,* ]] || return 1
  [[ "$cleaned" != *,,* ]] || return 1

  # Accept interactive comma-separated input and normalized local state.
  cleaned="${cleaned//,/ }"
  read -r -a parts <<< "$cleaned"
  [[ "${#parts[@]}" -ge 1 && "${#parts[@]}" -le "$MAX_DNS_SERVERS" ]] || return 1

  for item in "${parts[@]}"; do
    item="$(sanitize_input "$item")"
    [[ -n "$item" ]] || return 1
    valid_ipv4_address "$item" || return 1
    normalized="${normalized}${normalized:+ }${item}"
  done

  [[ -n "$normalized" ]] || return 1
  printf '%s\n' "$normalized"
}

dns_servers_csv() {
  local ns="$1"

  printf '%s\n' "${ns// /,}"
}

prompt_configure_dns() {
  local choice dns_input dns_servers default_dns default_choice
  local default_dns_csv
  local dns_domain="${1:-${DOMAIN:-}}" mode="" dns_status
  dns_domain="${dns_domain,,}"
  if [[ -z "$mode" && -z "${1:-}" && -n "${MD_EXPLICIT_DNS:-}" &&
    -z "${MD_BOOTSTRAP_DNS:-}" && -n "$dns_domain" ]] &&
    check_domain_srv "$dns_domain"; then
    log "System DNS already resolves LDAP and Kerberos SRV for ${dns_domain}; DNS unchanged"
    return 0
  fi
  if [[ -n "${1:-}" ]]; then
    mode=bootstrap
  elif [[ -n "${MD_EXPLICIT_DNS:-}" ]]; then
    MD_DNS_SERVER="$MD_EXPLICIT_DNS"
    if [[ "$MD_DNS_SERVER" == "${MD_BOOTSTRAP_DNS:-}" ]] &&
      { [[ -z "$dns_domain" ]] || check_domain_srv "$dns_domain"; }; then
      return 0
    fi
    md_set_resolv_first "$MD_DNS_SERVER" "$dns_domain" explicit ||
      die "$(ui_text "Failed to apply and verify DNS. Check the IP addresses and network." "Не удалось применить и проверить DNS. Проверьте IP-адреса и сеть.")"
    return 0
  fi
  if [[ -z "$mode" && -n "$dns_domain" ]] && check_domain_srv "$dns_domain"; then
    log "System DNS already resolves LDAP and Kerberos SRV for ${dns_domain}; DNS unchanged"
    return 0
  fi

  if env_has_key MD_DNS_SERVER; then
    dns_input="${MD_DNS_SERVER:-}"

    case "$dns_input" in
      "" )
        warn "MD_DNS_SERVER is empty in environment; asking DNS interactively"
        ;;
      0|no|No|NO|none|None|NONE|skip|Skip|SKIP)
        log "DNS configuration skipped by environment"
        return 0
        ;;
      *)
        if ! dns_servers="$(normalize_dns_servers "$dns_input")"; then
          die "Invalid MD_DNS_SERVER in environment. Example: 192.168.1.10 or 8.8.8.8,1.1.1.1"
        fi

        log "DNS input validated: $(dns_servers_csv "$dns_servers")"
        log "Using DNS servers from environment: ${dns_servers}"
        MD_DNS_SERVER="$dns_servers"
        md_set_resolv_first "$dns_servers" "$dns_domain" "$mode" || die "Failed to set and verify DNS from environment"
        return 0
        ;;
    esac
  fi

  default_dns="${SAVED_DNS_SERVERS:-}"
  default_dns_csv=""
  default_choice=1
  if [[ -n "$default_dns" ]]; then
    default_dns_csv="$(dns_servers_csv "$default_dns")"
  fi

  if [[ "$mode" != bootstrap ]]; then
    tty_echo "${YELLOW}$(ui_text "Set MULTIDIRECTORY DNS servers?" "Настроить DNS-серверы MULTIDIRECTORY?")${NC}"
    if [[ -n "$default_dns_csv" ]]; then
      tty_echo "1. $(ui_text "Yes" "Да") (${default_dns_csv})"
    else
      tty_echo "1. $(ui_text "Yes" "Да")"
    fi
    tty_echo "2. $(ui_text "No" "Нет")"

    while true; do
      read_tty choice "$(ui_text "Select (1/2) [${default_choice}]:" "Выберите (1/2) [${default_choice}]:")" || return 1
      choice="${choice:-$default_choice}"
      case "$choice" in
        1) break ;;
        2) log "DNS configuration skipped"; return 0 ;;
        *) warn "$(ui_text "Enter 1 or 2." "Введите 1 или 2.")" ;;
      esac
    done
  fi

  while true; do
    dns_input=""
    dns_servers=""
    if [[ -n "$default_dns_csv" ]]; then
      read_tty dns_input "$(ui_text "Enter DNS server IPs, separated by comma [${default_dns_csv}]:" "Введите IP-адреса DNS-серверов через запятую [${default_dns_csv}]:")" || return 1
      dns_input="${dns_input:-$default_dns_csv}"
    else
      read_tty dns_input "$(ui_text "Enter DNS server IPs, separated by comma [example: 192.168.1.10 or 8.8.8.8,1.1.1.1]:" "Введите IP-адреса DNS-серверов через запятую [пример: 192.168.1.10 или 8.8.8.8,1.1.1.1]:")" || return 1
    fi
    if dns_servers="$(normalize_dns_servers "$dns_input")"; then
      log "DNS input validated: $(dns_servers_csv "$dns_servers")"
      MD_DNS_SERVER="$dns_servers"
      if md_set_resolv_first "$dns_servers" "$dns_domain" "${mode:-explicit}"; then
        return 0
      else
        dns_status=$?
      fi
      if [[ "$dns_status" == 2 ]]; then
        domain_dns_error
        continue
      fi
      die "$(ui_text "Failed to apply and verify DNS. Check the IP addresses and network." "Не удалось применить и проверить DNS. Проверьте IP-адреса и сеть.")"
    else
      warn "$(ui_text "Invalid DNS input. Example: 192.168.1.10 or 8.8.8.8,1.1.1.1" "Некорректные DNS-адреса. Пример: 192.168.1.10 или 8.8.8.8,1.1.1.1")"
    fi
  done
}
