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

from . import domain, legacy, transaction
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
    ctx.lang = lang
    ctx.profile = getattr(args, "profile", False)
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
        if lang == "ru":
            print("Не хватает пакетов или команд: " + ", ".join(missing) if missing else "Зависимости найдены.")
        else:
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
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another mdjoin operation is running") from error
        syslog.openlog("mdjoin")
        syslog.syslog("start " + action)
        ctx.journal = True
        ctx.phase("preflight")
        code = 1
        try:
            code = change(ctx, args, action, lang)
        except BaseException as error:
            syslog.syslog(syslog.LOG_ERR, action + " failed: " + type(error).__name__)
            raise
        finally:
            ctx.report(action, code == 0)
        syslog.syslog(action + " exit " + str(code))
        return code


def change(ctx, args, action, lang):
    if action == "recover":
        transaction.recover(ctx)
        legacy.recover(ctx)
        return 0
    if (transaction.folder(ctx) / "pending").exists() or (
        transaction.folder(ctx) / "leaving"
    ).exists():
        raise RuntimeError("Run mdjoin recover first")
    if action == "install":
        Packages(ctx).install(args.edition)
        ctx.progress("Пакеты установлены. Можно войти в домен.", "Packages installed. Ready to join.")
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
    if action in ("join", "rejoin", "leave", "renew-certificate"):
        legacy.adopt(ctx)
    if action in ("join", "rejoin"):
        domain.connect(ctx, action, args.server)
    elif action == "renew-certificate":
        domain.renew(ctx)
    elif action == "leave":
        domain.leave(ctx, args.offline)
    return 0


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
    parser.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--profile", action="store_true", help="Print stage timings in milliseconds to stderr")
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
    if args.edition and args.action != "install":
        parser.error("--edition requires install")
    actions = [(args.action, args.lang or "ru")] if args.action else menu(args.lang)
    code = 0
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
                message = str(error)
                if message.startswith("Missing: ") and action == "join" and not args.action:
                    print(("Не хватает пакетов или команд: " if lang == "ru" else "Missing: ") + message[9:])
                    prompt = ("Установить пакеты? 1. Да  2. Нет [2] " if lang == "ru"
                              else "Install packages? 1. Yes  2. No [2] ")
                    code = 1
                    if input(prompt).strip() == "1":
                        try:
                            code = execute(args, "install", lang)
                        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                            print(str(exc), file=sys.stderr)
                    continue
                if lang == "ru" and message.startswith("Missing: "):
                    message = "Не хватает пакетов или команд: " + message[9:] + ". Сначала установите пакеты."
                print(message, file=sys.stderr)
                code = 1
            if args.action:
                return code
    except (KeyboardInterrupt, EOFError):
        return 130
    return code


if __name__ == "__main__":
    sys.exit(main())
