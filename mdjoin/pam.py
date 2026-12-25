"""PAM and name service configuration. All changes require an active backup."""

import shutil

from .packages import Packages


def _contains(line, module):
    return module in line.partition("#")[0].split()


def _insert(lines, module, entry, before=None):
    if any(_contains(line, module) for line in lines):
        return
    index = next(
        (i for i, line in enumerate(lines) if before and _contains(line, before)),
        len(lines),
    )
    lines.insert(index, entry)


def _astra_nss(text):
    databases = ("passwd", "group", "shadow", "netgroup", "automount")
    seen = set()
    result = []
    for line in text.splitlines():
        config, marker, comment = line.partition("#")
        db, sep, values = config.partition(":")
        key = db.strip()
        if sep and key in databases:
            seen.add(key)
            if "sss" not in values.split():
                config = config.rstrip() + " sss"
        elif sep and key == "sudoers":
            services = [item for item in values.split() if item != "sss"]
            config = db + ": " + (" ".join(services) or "files")
        if marker and config and not config.endswith((" ", "\t")):
            config += " "
        result.append(config + marker + comment)
    result.extend(db + ": files sss" for db in databases if db not in seen)
    return "\n".join(result) + "\n"


def _astra(ctx, pam, nss):
    stacks = {
        name: (pam / ("common-" + name)).read_text().splitlines()
        for name in ("auth", "account", "password", "session")
    }
    if not any(_contains(line, "pam_kiosk2.so") for line in stacks["session"]):
        raise RuntimeError("Astra SE: common-session lacks pam_kiosk2.so")
    _insert(
        stacks["auth"],
        "pam_sss.so",
        "auth sufficient pam_sss.so try_first_pass",
        "pam_unix.so",
    )
    _insert(
        stacks["account"], "pam_sss.so", "account sufficient pam_sss.so", "pam_unix.so"
    )
    _insert(
        stacks["password"],
        "pam_sss.so",
        "password [success=1 default=ignore] pam_sss.so use_authtok",
        "pam_deny.so",
    )
    _insert(stacks["session"], "pam_sss.so", "session optional pam_sss.so")
    _insert(
        stacks["session"],
        "pam_mkhomedir.so",
        "session optional pam_mkhomedir.so skel=/etc/skel umask=0022",
    )
    ctx.write(nss, _astra_nss(nss.read_text()), 0o644)
    for name, lines in stacks.items():
        path = pam / ("common-" + name)
        text = "\n".join(lines) + "\n"
        if text != path.read_text():
            ctx.write(path, text, path.stat().st_mode & 0o777)


def _authselect(ctx, nss):
    # authselect writes both public links and a private copy of generated data.
    stacks = (
        "system-auth",
        "password-auth",
        "fingerprint-auth",
        "smartcard-auth",
        "switchable-auth",
        "postlogin",
    )
    generated = stacks + ("nsswitch.conf", "dconf-db", "dconf-locks")
    paths = [
        nss,
        ctx.root / "etc/dconf/db/distro.d/20-authselect",
        ctx.root / "etc/dconf/db/distro.d/locks/20-authselect",
    ]
    paths.extend(ctx.root / "etc/pam.d" / name for name in stacks)
    paths.extend(
        ctx.root / "etc/authselect" / name
        for name in generated + ("authselect.conf", "user-nsswitch.conf")
    )
    paths.extend(
        ctx.root / "var/lib/authselect" / name
        for name in generated + ("checksum", "user-nsswitch-created")
    )
    for path in paths:
        ctx.backup(path)
    if ctx.run(["authselect", "check"], check=False).returncode == 0:
        (ctx.backup_dir / "authselect.valid").touch(mode=0o600)
    ctx.run(["authselect", "select", "sssd", "with-mkhomedir", "--force"])
    ctx.run(["authselect", "check"])
    lines = nss.read_text().splitlines()
    for db in ("passwd", "group"):
        if not any(
            line.lstrip().startswith(db + ":") and _contains(line, "sss")
            for line in lines
        ):
            raise RuntimeError(f"authselect: NSS database {db} does not use SSSD")


def verify_restored(ctx):
    if ctx.backup_dir and (ctx.backup_dir / "authselect.valid").exists():
        ctx.run(["authselect", "check"])


def configure(ctx):
    platform = Packages(ctx)
    pam = ctx.root / "etc/pam.d"
    nss = ctx.root / "etc/nsswitch.conf"
    if ctx.dry_run:
        ctx.log("PAM/NSS: " + platform.detect())
        return
    if platform.detect() == "astra" and platform.release.get("VARIANT_ID") == "se":
        return _astra(ctx, pam, nss)
    if platform.rpm and not platform.alt:
        if shutil.which("authselect"):
            _authselect(ctx, nss)
        else:
            ctx.write(nss, (ctx.assets / "nsswitch.conf").read_bytes(), 0o644)
        ctx.run(["systemctl", "enable", "--now", "oddjobd.service"], check=False)
        return
    if platform.alt:
        names = ["system-auth", "su", "sshd"]
        names.extend(
            name
            for name in ("gdm-password", "login", "common-login")
            if (pam / name).is_file()
        )
        prefix = "alt-"
    elif platform.deb:
        names = ["common-auth", "common-account", "common-session", "common-password"]
        prefix = ""
    else:
        raise RuntimeError("Unsupported PAM platform: " + platform.detect())
    # Load all templates before replacing the first authentication file.
    files = {
        pam / name: (ctx.assets / "pam.d" / (prefix + name)).read_bytes()
        for name in names
    }
    ctx.write(nss, (ctx.assets / "nsswitch.conf").read_bytes(), 0o644)
    for path, content in files.items():
        ctx.write(path, content, 0o644)
    if platform.alt:
        sudo = ctx.root / "usr/bin/sudo"
        if sudo.is_file() and not sudo.is_symlink() and sudo.stat().st_uid == 0:
            ctx.backup(sudo)
            sudo.chmod(0o4711)
