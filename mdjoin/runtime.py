"""System operations and reversible file replacements."""

import json
import os
import subprocess
import shutil
import syslog
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent / "linux" / ".join-to-domain"


class Context:
    def __init__(self, root=Path("/"), dry_run=False, debug=False):
        self.root = Path(root)
        self.assets = BASE / "files"
        self.debug = debug
        self.journal = False
        self.dry_run = dry_run
        self.backup_dir = None
        self._files = {}

    def log(self, message):
        if self.journal:
            syslog.syslog(str(message))
        print(message, flush=True)

    def run(self, args, check=True, **kwargs):
        if self.dry_run:
            raise RuntimeError("Execution disabled during dry-run")
        if self.debug:
            self.log("Running " + str(args[0]))
        kwargs.setdefault("text", True)
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
        return subprocess.run(args, check=check, **kwargs)

    def backup(self, path):
        if self.dry_run:
            return
        path = Path(path)
        if path in self._files:
            return
        if not self.backup_dir:
            raise RuntimeError("No active backup")
        rel = path.relative_to(self.root)
        if ".." in rel.parts or not rel.parts:
            raise ValueError("Invalid backup path")
        saved = self.backup_dir / "files" / rel
        if path.is_symlink() or path.exists():
            if path.is_dir() and not path.is_symlink():
                raise ValueError("Expected file")
            saved.parent.mkdir(parents=True, exist_ok=True)
            self.run(["cp", "-a", "--", str(path), str(saved)])
            self._files[path] = saved
        else:
            self._files[path] = None

        if (self.backup_dir / "files.json").exists():
            from .transaction import atomic

            entries = [
                (str(p.relative_to(self.root)), s is not None)
                for p, s in self._files.items()
            ]
            atomic(self.backup_dir / "files.json", json.dumps(entries))

    def write(self, path, data, mode=0o600):
        path = Path(path)
        self.backup(path)
        if self.dry_run:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as out:
            try:
                out.write(data if isinstance(data, bytes) else data.encode())
                out.flush()
                os.fchmod(out.fileno(), mode)
                os.fsync(out.fileno())
                out.close()
                os.replace(out.name, path)
            finally:
                if os.path.exists(out.name):
                    os.unlink(out.name)

    def restore(self):
        for path, saved in reversed(list(self._files.items())):
            if saved is None:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    path.unlink()
            else:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                self.run(
                    ["cp", "-aT", "--remove-destination", "--", str(saved), str(path)]
                )
        self._files.clear()
