"""Read state as data. Never source a file produced by a previous installation."""

import re

LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
DOMAIN = re.compile(LABEL + r"(?:\." + LABEL + r")+")
PUBLIC = {
    "DOMAIN",
    "EDITION",
    "FQDN",
    "HOSTNAME",
    "API_HOST",
    "JOINED_AT",
    "CONTROLLER_FQDN",
    "WITH_SALT",
    "DNS_SERVERS",
}


def parse(text):
    result = {}
    for line in text.splitlines():
        match = re.fullmatch(r"(?:export\s+)?([A-Z0-9_]+)=(.*)", line.strip())
        if not match:
            continue
        key, value = match.groups()
        value = value.strip()
        if value.startswith(('"', "'")):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError("Invalid join.env field " + key)
            if value.startswith('"'):
                slash = chr(92)
                value = (
                    value[1:-1]
                    .replace(slash + chr(34), chr(34))
                    .replace(slash * 2, slash)
                )
            else:
                value = value[1:-1]
        result.setdefault(key, value)
    return result


def status(ctx):
    state = ctx.root / "etc/MultiDirectory/state"
    source = state / "join.env"
    pending = any(
        (state / item).exists()
        for item in ("transaction.env", "active-backup", "rollback-in-progress")
    )
    native = state.parent / "python"
    try:
        fields = parse(source.read_text()) if source.exists() else {}
    except ValueError:
        # A damaged record is not proof of an unjoined host, and must not hide
        # an operation marker whose backup can still be recovered.
        fields = {}
    if pending or (native / "pending").exists() or (native / "leaving").exists():
        phase = "interrupted"
    elif source.exists():
        phase = "recorded" if DOMAIN.fullmatch(fields.get("DOMAIN", "")) else "invalid"
    else:
        phase = "no_record"
    return dict(state=phase, **{k.lower(): v for k, v in fields.items() if k in PUBLIC})
