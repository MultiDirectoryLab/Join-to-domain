"""CLI and interactive Linux launcher."""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import syslog
from http.client import HTTPException

from . import compat, domain, transaction
from .api import Client
from .dns import DNS
from .packages import Packages
from .runtime import Context
from .state import DOMAIN, status

LABELS = {
    "ru": (
        "Установить пакеты",
        "Войти в домен",
        "Выйти из домена",
        "Повторно войти",
        "Обновить TLS-сертификат",
        "Перезагрузить",
        "Выход",
    ),
    "en": (
        "Install packages",
        "Join",
        "Leave",
        "Rejoin",
        "Renew TLS certificate",
        "Reboot",
        "Exit",
    ),
}
MENU = ("install", "join", "leave", "rejoin", "renew-certificate", "reboot")


def menu(lang):
    if not lang:
        lang = (
            "en"
            if input("1. Русский / 2. English [1] ").strip().lower() in ("2", "en")
            else "ru"
        )
    while True:
        print("\nMultiDirectory")
        for i, label in enumerate(LABELS[lang], 1):
            print(f"{i}. {label}")
        choice = input("> ").strip().lower()
        if choice in ("7", "q", "quit", "exit"):
            return
        if choice in ("1", "2", "3", "4", "5", "6"):
            yield MENU[int(choice) - 1], lang


def execute(args, action, lang):
    ctx = Context(dry_run=args.dry_run, debug=args.debug)
    if action == "status":
        report = status(ctx)
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            for k, v in report.items():
                print(f"{k}: {v}")
        return 0
    if args.dry_run:
        if action == "install":
            Packages(ctx).install()
        else:
            print("dry-run:", action, args.server or "")
        return 0
    if action == "diagnose":
        missing = Packages(ctx).missing()
        print("Missing:", ", ".join(missing) or "-")
        domain = status(ctx).get("domain")
        dns_ok = not domain or (DOMAIN.fullmatch(domain) and DNS(ctx).check_srv(domain))
        if args.server and "dig" not in missing:
            client = Client(ctx, args.server)
            client.install_certificate(probe=True)
            print(json.dumps(client.service_info(), ensure_ascii=False))
        return int(bool(missing) or not dns_ok)
    if os.geteuid():
        raise PermissionError("Run as root / Требуются права root")
    with open("/run/mdjoin.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        syslog.openlog("mdjoin")
        syslog.syslog("start " + action)
        ctx.journal = True
        try:
            code = change(ctx, args, action, lang)
        except BaseException as error:
            syslog.syslog(syslog.LOG_ERR, action + " failed: " + type(error).__name__)
            raise
        syslog.syslog(action + " exit " + str(code))
        return code


def change(ctx, args, action, lang):
    if action == "recover":
        transaction.recover(ctx)
        return 0
    if (transaction.folder(ctx) / "pending").exists() or (
        transaction.folder(ctx) / "leaving"
    ).exists():
        raise RuntimeError("Run mdjoin recover first")
    managed = bool(transaction.generations(ctx))
    if args.compat and managed:
        raise RuntimeError("Python membership requires native recovery")
    native = (
        managed
        or args.native
        or (not args.compat and status(ctx)["state"] == "no_record")
    )
    if action == "install" and (args.edition or native):
        Packages(ctx).install(args.edition)
        return 0
    if action == "remove-packages":
        Packages(ctx).remove()
        return 0
    if action == "reboot":
        prompt = (
            "Перезагрузить компьютер? 1. Да 2. Нет "
            if lang == "ru"
            else "Reboot? 1. Yes 2. No "
        )
        if input(prompt).strip() != "1":
            return 0
        if (
            not shutil.which("systemctl")
            or ctx.run(["systemctl", "reboot"], check=False).returncode
        ):
            ctx.run(["reboot"])
        return 0
    if native:
        if action in ("join", "rejoin"):
            domain.connect(ctx, action, args.server)
        elif action == "renew-certificate":
            domain.renew(ctx)
        elif action == "leave":
            domain.leave(ctx, args.offline)
        return 0
    if args.offline:
        raise RuntimeError(
            "Use the interactive offline option for legacy installations"
        )
    return compat.execute(ctx, action, lang, args.server)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="mdjoin")
    parser.add_argument(
        "action",
        nargs="?",
        choices=MENU + ("status", "diagnose", "recover", "remove-packages"),
    )
    parser.add_argument("--lang", choices=["ru", "en"])
    parser.add_argument("--server")
    parser.add_argument("--edition", choices=["community", "enterprise"])
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--compat",
        action="store_true",
        help="Use the Bash workflow for legacy installations",
    )
    modes.add_argument(
        "--native",
        action="store_true",
        help="Experimental Python backend for clean test machines",
    )
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.offline and args.action != "leave":
        parser.error("--offline requires leave")
    if args.json and args.action != "status":
        parser.error("--json requires status")
    if args.server is not None and (
        args.action not in ("join", "rejoin", "diagnose")
        or not DOMAIN.fullmatch(args.server)
    ):
        parser.error("--server requires join, rejoin or diagnose and a domain or IPv4")
    if args.edition and (args.action != "install" or args.compat):
        parser.error("--edition requires install")
    actions = [(args.action, args.lang or "ru")] if args.action else menu(args.lang)
    try:
        for action, lang in actions:
            try:
                code = execute(args, action, lang)
            except (
                OSError,
                RuntimeError,
                ValueError,
                KeyError,
                HTTPException,
                subprocess.SubprocessError,
            ) as error:
                print(str(error), file=sys.stderr)
                code = 1
            if args.action:
                return code
    except (KeyboardInterrupt, EOFError):
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
