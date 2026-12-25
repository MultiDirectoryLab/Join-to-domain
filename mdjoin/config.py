"""Local Kerberos, SSSD and login configuration for a managed join."""

import os
import re
import shutil
import tempfile
from pathlib import Path

from .dns import normalize_servers, valid_hostname
from .packages import Packages
from .state import DOMAIN


def preflight(ctx):
    """Check compatibility before requesting a keytab or changing local files."""
    platform = Packages(ctx)
    astra = platform.detect() == "astra" and platform.release.get("VARIANT_ID") == "se"
    switch = ctx.root / "etc/parsec/mswitch.conf"
    if astra and (switch.is_symlink() or (switch.exists() and not switch.is_file())):
        raise RuntimeError("Unsupported PARSEC switch file")
    sssd = ctx.root / "etc/sssd"
    snippets = sssd / "conf.d"
    if (
        sssd.is_symlink()
        or snippets.is_symlink()
        or (not astra and snippets.exists() and any(snippets.iterdir()))
    ):
        raise RuntimeError("Existing SSSD snippets require the compatibility workflow")
    if platform.alt and not shutil.which("sssctl"):
        raise RuntimeError("Install sssd-tools to validate SSSD on ALT Linux")


def _template(ctx, name, values):
    content = (ctx.assets / name).read_text()
    for key, value in values.items():
        content = content.replace("__" + key + "__", value)
    if re.search(r"__[A-Z0-9_]+__", content):
        raise ValueError(f"Unresolved template placeholder: {name}")
    return content


def _principal(listing, hostname, domain):
    # Retain exact casing from klist for SSSD and prefer the FQDN over short name.
    names = {
        line.split()[-1].lower(): line.split()[-1]
        for line in listing.splitlines()
        if line.strip()
    }
    for host in (f"{hostname}.{domain}", hostname):
        match = names.get(f"host/{host}@{domain}".lower())
        if match:
            return match
    raise ValueError("No matching host principal in Kerberos keytab")


def _authenticate(ctx, principal, keyfile, domain, base):
    # Never overwrite the administrator's credentials or use their ticket cache.
    with tempfile.TemporaryDirectory(prefix="mdjoin-krb-") as directory:
        cache = Path(directory) / "ccache"
        ldap = Path(directory) / "ldap.conf"
        uri = "ldap://" + domain
        ldap.write_text(f"SASL_NOCANON on\nURI {uri}\nBASE {base}\n")
        env = dict(
            os.environ,
            KRB5CCNAME="FILE:" + str(cache),
            KRB5_CONFIG=str(ctx.root / "etc/krb5.conf"),
            LDAPCONF=str(ldap),
        )
        ctx.phase("kerberos.kinit")
        ctx.run(["kinit", "-k", "-t", str(keyfile), principal], env=env, timeout=30)
        ctx.phase("kerberos.kvno")
        ctx.run(["kvno", f"ldap/{domain}@{domain.upper()}"], env=env, timeout=30)
        ctx.phase("ldap.gssapi")
        ctx.run(
            [
                "ldapwhoami",
                "-Q",
                "-N",
                "-Y",
                "GSS-SPNEGO",
                "-o",
                "nettimeout=5",
                "-H",
                uri,
            ],
            env=env,
            timeout=30,
        )


def configure(ctx, hostname, domain, servers, keytab):
    """Return the host principal. The caller owns service state and rollback."""
    preflight(ctx)
    domain = domain.lower()
    if (
        not valid_hostname(hostname)
        or not DOMAIN.fullmatch(domain)
        or len(domain) > 253
        or re.fullmatch(r"[0-9.]+", domain)
    ):
        raise ValueError("Invalid host or domain name")
    base = ",".join("dc=" + part for part in domain.split("."))
    values = {
        "DOMAIN": domain,
        "REALM": domain.upper(),
        "KDC": domain,
        "KADMIN": domain,
        "LDAP_SEARCH_BASE": base,
        "LDAP_USER_BASE": base,
        "LDAP_GROUP_BASE": base,
        "URI": "ldap://" + domain,
        "HOSTNAME": hostname,
        "FQDN": f"{hostname}.{domain}",
        "LDAP_COMPUTER_OU": "cn=computers," + base,
        "MD_DNS_SERVER": " ".join(normalize_servers(servers)) if servers else "",
    }
    if ctx.dry_run:
        ctx.log("Configure Kerberos, SSSD and login settings for " + values["FQDN"])
        return None
    if not isinstance(keytab, bytes) or keytab[:2] not in (b"\x05\x01", b"\x05\x02"):
        raise ValueError("Invalid keytab format")

    etc = ctx.root / "etc"
    keyfile = etc / "krb5.keytab"
    ctx.write(etc / "krb5.conf", _template(ctx, "krb5.conf", values), 0o644)
    ctx.write(keyfile, keytab, 0o600)
    listing = ctx.run(["klist", "-k", str(keyfile)], timeout=30).stdout
    principal = _principal(listing, hostname, domain)
    _authenticate(ctx, principal, keyfile, domain, base)

    ctx.phase("sssd.config")
    values["LDAP_SASL_AUTHID"] = principal
    platform = Packages(ctx)
    switch = etc / "parsec/mswitch.conf"
    parsec = (
        platform.detect() == "astra"
        and platform.release.get("VARIANT_ID") == "se"
        and switch.is_file()
    )
    template = "astra-se-parsec-sssd.conf" if parsec else "default-sssd.conf"
    config = _template(ctx, "sssd.conf.d/" + template, values)
    if re.search(r"(?im)^\s*ldap_default_(?:authtok|bind_dn)\s*=", config):
        raise ValueError("Password-based LDAP authentication is not supported")
    sssd = etc / "sssd"
    sssd.mkdir(mode=0o700, exist_ok=True)
    (sssd / "conf.d").mkdir(mode=0o700, exist_ok=True)
    ctx.write(sssd / "sssd.conf", config, 0o600)
    if shutil.which("sssctl"):
        ctx.phase("sssd.check")
        ctx.run(["sssctl", "config-check"], timeout=30)
    else:
        ctx.log("sssctl unavailable; SSSD config-check skipped")

    ctx.phase("login.config")
    if platform.detect() == "astra" and platform.release.get("VARIANT_ID") == "se":
        route_diagnostics(ctx)
    if parsec:
        retained = [
            line
            for line in switch.read_text().splitlines()
            if not re.match(r"^\s*(mac|audit|mic):", line)
        ]
        retained.extend(db + ": sssd" for db in ("mac", "audit", "mic"))
        ctx.backup(switch)
        # Keep Astra ownership, mode and security labels on the original inode.
        switch.write_text("\n".join(retained) + "\n")

    if shutil.which("sshd"):
        ctx.write(
            etc / "ssh/sshd_config.d/ssh_md.conf",
            _template(ctx, "ssh_md.conf", values),
            0o644,
        )
    helper = Path(__file__).with_name("accounts.py")
    if helper.is_file():
        ctx.write(ctx.root / "usr/local/sbin" / "md-cache-accountsservice-user", helper.read_bytes(), 0o755)
    for folder, mode in (("profile.d", 0o644), ("sudoers.d", 0o440)):
        for path in sorted((ctx.assets / folder).glob("*")):
            if path.is_file():
                ctx.write(
                    etc / folder / path.name,
                    _template(ctx, folder + "/" + path.name, values),
                    mode,
                )
    if shutil.which("visudo"):
        ctx.run(["visudo", "-cf", str(etc / "sudoers")], timeout=30)
    else:
        ctx.log("visudo unavailable; sudoers validation skipped")
    return principal


def route_diagnostics(ctx):
    """Keep the Astra SSSD diagnostic in the log and off root consoles."""
    folder = ctx.root / "etc/syslog-ng"
    conf = folder / "syslog-ng.conf"
    dropin = folder / "conf.d/90-multidirectory-capabilities.conf"
    if not shutil.which("syslog-ng") or not conf.is_file() or conf.is_symlink():
        return
    original = conf.read_text()
    if '@include "/etc/syslog-ng/conf.d/*.conf"' not in original or not re.search(
        r"(?m)^\s*source s_src\s*\{", original
    ):
        return
    condition = 'program("^sssd$") and message("^Those capabilities aren.t needed and can be removed:")'
    exclude = "filter { not (" + condition + "); }; "
    lines = []
    for line in original.splitlines(keepends=True):
        if (
            re.match(r"^\s*log\s*\{", line)
            and exclude not in line
            and re.search(r"destination\(d_(console|console_all|xconsole)\)", line)
        ):
            line = line.replace("destination(", exclude + "destination(", 1)
        lines.append(line)
    if lines == original.splitlines(keepends=True):
        return
    (ctx.backup_dir / "syslog-ng").touch()
    ctx.backup(conf)
    conf.write_text("".join(lines))
    ctx.write(
        dropin,
        'destination d_md_sssd_capabilities { file("/var/log/multidirectory-join.log" '
        'owner("root") group("root") perm(0600)); };\n'
        "log { source(s_src); filter { "
        + condition
        + "; }; destination(d_md_sssd_capabilities); };\n",
        0o644,
    )
    ctx.run(["syslog-ng", "--syntax-only"])
    ctx.run(["systemctl", "reload", "syslog-ng"])
