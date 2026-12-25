"""Package operations for DEB, RPM and ALT's apt-rpm."""

import os
import shlex
import shutil
import tempfile

from .service import defer_start

BASE = ["ca-certificates", "openssl", "curl", "jq", "file", "sudo"]
DEB = [
    "ldap-utils",
    "krb5-user",
    "sssd",
    "sssd-tools",
    "libnss-sss",
    "libpam-sss",
    "libpam-modules",
    "oddjob",
    "oddjob-mkhomedir",
]
RPM_APT = ["openldap-clients", "krb5-workstation", "sssd", "sssd-tools"]
RPM = RPM_APT + ["sssd-client", "oddjob", "oddjob-mkhomedir"]
ALT = [
    "openldap-clients",
    "krb5-kinit",
    "sssd",
    "sssd-tools",
    "libsasl2-plugin-gssapi",
    "samba-dc-libs",
    "sssd-ldap",
    "sssd-krb5",
]
ASTRA_SE = [
    "libparsec-" + part + "db-sssd3" for part in ("", "mac-", "mic-", "aud-", "cap-")
]
ASTRA_SE.append("sssd-dbus")
SALT = {"salt", "salt-common", "salt-minion"}
REMOVABLE = (set(DEB + RPM + ASTRA_SE) | SALT) - {"libpam-modules"}
INSTALLED = "packages-installed-by-script.list"
LOCAL = "local-packages-installed-by-script.list"


def select_edition():
    edition = os.getenv("EDITION")
    if edition in ("community", "enterprise"):
        return edition
    salt = os.getenv("WITH_SALT")
    if salt in ("0", "1"):
        return "enterprise" if salt == "1" else "community"
    while True:
        answer = input("1. Enterprise\n2. Community\n[1]: ").strip() or "1"
        if answer in ("1", "2"):
            return "enterprise" if answer == "1" else "community"


class Packages:
    def __init__(self, ctx):
        self.ctx = ctx
        self.run = ctx.run
        self.state = ctx.root / "var/lib/MultiDirectory/install"
        self.release = {}
        for line in (ctx.root / "etc/os-release").read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key in ("ID", "ID_LIKE", "VARIANT_ID"):
                self.release[key] = " ".join(shlex.split(value, comments=True))
        family = set(self.release.get("ID_LIKE", "").split())
        self.alt = self.detect() == "altlinux" or bool(
            family & {"altlinux", "sisyphus"}
        )
        self.deb = not self.alt and (
            self.detect() in ("debian", "ubuntu", "astra") or "debian" in family
        )
        self.rpm = (
            self.alt
            or self.detect()
            in ("rhel", "centos", "rocky", "almalinux", "fedora", "redos")
            or bool(family & {"rhel", "fedora"})
        )

    def detect(self):
        return self.release.get("ID", "")

    @property
    def manager(self):
        if self.deb:
            choices = ["apt-get"]
        elif self.rpm:
            choices = (
                ["apt-get", "dnf", "yum"] if self.alt else ["dnf", "yum", "apt-get"]
            )
        else:
            raise RuntimeError("Unsupported OS: " + self.detect())
        for name in choices:
            if shutil.which(name):
                return name
        raise RuntimeError("No package manager: " + ", ".join(choices))

    def required(self):
        pm = self.manager
        if self.deb:
            packages = BASE + DEB
        elif self.alt:
            packages = BASE + ALT
        else:
            packages = BASE + (RPM_APT if pm == "apt-get" else RPM)
        if not shutil.which("dig"):
            packages.append("dnsutils" if self.deb else "bind-utils")
        if self.detect() == "astra" and self.release.get("VARIANT_ID") == "se":
            packages.extend(ASTRA_SE)
        return packages

    def _query(self, args):
        result = self.run(args, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _installed(self, name):
        if self.deb:
            return self._status(name) == "install ok installed"
        return self.run(["rpm", "-q", name], check=False).returncode == 0

    def _status(self, name):
        return self._query(["dpkg-query", "-W", "-f=${Status}", name])

    def missing(self):
        packages = self.required()
        commands = [
            "openssl",
            "curl",
            "jq",
            "file",
            "sudo",
            "ldapwhoami",
            "kinit",
            "klist",
            "kvno",
            "sssd",
            "sssctl",
            "dig",
        ]
        if "oddjob" in packages:
            commands.append("oddjobd")
        missing = [pkg for pkg in packages if not self._installed(pkg)]
        missing.extend(
            cmd for cmd in commands if not shutil.which(cmd) and cmd not in missing
        )
        return missing

    def _read(self, name):
        path = self.state / name
        return set(path.read_text().splitlines()) if path.exists() else set()

    def _write(self, name, lines):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state.chmod(0o700)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.state, delete=False) as out:
            for line in sorted(lines):
                out.write(line + "\n")
        os.replace(out.name, self.state / name)

    def _snapshot(self, name):
        cmd = (
            ["dpkg-query", "-W", "-f=${binary:Package}\\n"]
            if self.deb
            else ["rpm", "-qa", "--qf", "%{NAME}\\n"]
        )
        packages = set(self.run(cmd).stdout.splitlines())
        self._write(name, packages)
        return packages

    def _has_unit(self):
        return any(
            (self.ctx.root / folder / "systemd/system/salt-minion.service").is_file()
            for folder in ("lib", "usr/lib", "etc")
        )

    def _require_salt(self):
        binary = shutil.which("salt-minion")
        if not binary:
            raise RuntimeError("Missing salt-minion")
        if not self._has_unit():
            path = self.ctx.root / "etc/systemd/system/salt-minion.service"
            with path.open("x") as unit:
                unit.write(
                    "[Unit]\nDescription=The Salt Minion\nDocumentation=man:salt-minion(1)\n"
                    "After=network-online.target\nWants=network-online.target\n\n"
                    "[Service]\nType=simple\nExecStart=/usr/bin/salt-minion\n"
                    "Restart=on-failure\nRestartSec=5s\nLimitNOFILE=16384\n\n"
                    "[Install]\nWantedBy=multi-user.target\n"
                )
            path.chmod(0o644)
            self.run(["systemctl", "daemon-reload"])

    def _skip_newer_alt(self, name, installed, bundled):
        comparison = self.run(["rpmevrcmp", installed, bundled]).stdout.strip()
        if comparison not in ("-1", "0", "1"):
            raise RuntimeError("Cannot safely compare Salt RPM versions")
        if comparison != "1":
            return False
        if name == "salt-minion":
            if not self._has_unit():
                raise RuntimeError("Newer Salt lacks unit; refusing downgrade")
            self.run(["salt-minion", "--version"])
            salt = ["salt-call", "--local", "--retcode-passthrough"]
            self.run(salt + ["test.version"])
            self.run(salt + ["sys.list_functions", "pkg"])
        self.ctx.log("Keeping newer " + name)
        return True

    def _deb_info(self, path):
        name = self.run(["dpkg-deb", "-f", path, "Package"]).stdout.strip()
        bundled = self.run(["dpkg-deb", "-f", path, "Version"]).stdout.strip()
        status = self._status(name)
        if status and status != "install ok installed":
            self.run(
                ["apt-get", "purge", "-y", name],
                check=False,
                env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
            )
        version = self._query(["dpkg-query", "-W", "-f=${Version}", name])
        return name, bundled, version if status == "install ok installed" else ""

    def _rpm_info(self, path):
        name = self.run(["rpm", "-qp", "--qf", "%{NAME}", path]).stdout.strip()
        fmt = "%{EPOCH}:%{VERSION}-%{RELEASE}"
        bundled = self.run(["rpm", "-qp", "--qf", fmt, path]).stdout.strip()
        installed = self._query(["rpm", "-q", "--qf", fmt, name])
        return (
            name,
            bundled.replace("(none):", "0:"),
            installed.replace("(none):", "0:"),
        )

    def _install_local(self, pm):
        ext = "deb" if self.deb else "rpm"
        folder = self.ctx.assets / ext
        pending, names = [], set()
        for path in sorted(folder.glob("*." + ext)):
            info = self._deb_info if self.deb else self._rpm_info
            name, bundled, installed = info(str(path))
            names.add(name)
            if (
                self.alt
                and installed
                and name in SALT
                and self._skip_newer_alt(name, installed, bundled)
            ):
                continue
            if (
                installed
                and installed == bundled
                and (
                    name != "salt-minion"
                    or (self._has_unit() and shutil.which("salt-minion"))
                )
            ):
                continue
            pending.append("./" + path.name)
        if pending:
            fallback = not self.deb and not self.alt
            result = self.run(
                [pm, "install", "-y"] + pending,
                cwd=str(folder),
                check=not fallback,
                env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
            )
            if fallback and result.returncode:
                self.run(["rpm", "-Uvh", "--replacepkgs"] + pending, cwd=str(folder))
            for name in names:
                if not self._installed(name):
                    raise RuntimeError("Local package installation failed: " + name)

    def install(self, edition=None):
        pm, packages = self.manager, self.required()
        self.ctx.log(" ".join([pm, "install", "-y"] + packages))
        if self.ctx.dry_run:
            return
        edition = edition or select_edition()
        if edition not in ("enterprise", "community"):
            raise ValueError("Invalid edition")
        salt = edition == "enterprise"
        self._write(
            "install.env", ["EDITION=" + edition, "WITH_SALT=" + str(int(salt))]
        )
        before = self._snapshot("packages-before.list")
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        try:
            if pm == "apt-get":
                self.ctx.phase("packages.index")
                self.ctx.progress("Обновление индекса пакетов…", "Updating package index...")
                self.run([pm, "update"], check=self.deb or self.alt, env=env)
            self.ctx.phase("packages.base")
            self.ctx.progress("Установка зависимостей…", "Installing dependencies...")
            self.run([pm, "install", "-y"] + packages, env=env)
            if pm != "apt-get":
                self.run([pm, "install", "-y", "authselect"], check=False)
            if self.alt:
                for name in packages:
                    self.run(["rpm", "-q", name])
            if salt:
                self.ctx.phase("packages.salt")
                self.ctx.progress("Установка Salt Minion…", "Installing Salt Minion...")
                if not self._has_unit() and not shutil.which("salt-minion"):
                    with defer_start(self.ctx):
                        self._install_local(pm)
                else:
                    self._install_local(pm)
        finally:
            self.ctx.phase("packages.verify")
            # Preserve ownership on retries and record partial installs.
            after = self._snapshot("packages-after.list")
            added = after - before
            self._write(INSTALLED, (self._read(INSTALLED) | added) & after)
            self._write(
                LOCAL, (self._read(LOCAL) | (added & SALT if salt else set())) & after
            )
        self.run(["systemctl", "daemon-reload"], check=False)
        if not shutil.which("dig"):
            raise RuntimeError("Missing dig")
        if salt:
            self._require_salt()

    def remove(self):
        if (self.ctx.root / "etc/MultiDirectory/state/join.env").exists():
            raise RuntimeError("Leave the domain before removing packages")
        pm = self.manager
        allowed = REMOVABLE | (set(ALT) if self.alt else set())
        targets = sorted((self._read(INSTALLED) | self._read(LOCAL)) & allowed)
        self.ctx.log("Packages to remove: " + ", ".join(targets))
        if self.ctx.dry_run:
            return
        self._write("packages-to-remove.list", targets)
        if targets:
            action = "purge" if pm == "apt-get" else "remove"
            self.run(
                [pm, action, "-y"] + targets,
                env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
            )
            for name in (INSTALLED, LOCAL):
                self._write(name, self._read(name).difference(targets))
            self.run(["systemctl", "daemon-reload"], check=False)
