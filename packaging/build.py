"""Build a self-contained client tree (Python and system tools are external)."""

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist"
NAME = "multidirectory-mdjoin"
DESCRIPTION = "MultiDirectory Linux domain client (Python preview)"
LAUNCHER = """#!/usr/bin/python3 -I
import sys
sys.path.insert(0, "/usr/lib/mdjoin")
from mdjoin.__main__ import main
sys.exit(main())
"""


def stage(tree, kind):
    target = tree / "usr/lib/mdjoin"
    target.mkdir(parents=True)
    for folder in ("mdjoin", "linux/.join-to-domain/files"):
        ignore = shutil.ignore_patterns(
            "__pycache__", "*.pyc", "md-gpupdate", "accountsservice",
            "*.rpm" if kind == "deb" else "*.deb"
        )
        shutil.copytree(ROOT / folder, target / folder, ignore=ignore)
    shutil.copyfile(ROOT / "LICENSE", target / "LICENSE")
    launcher = tree / "usr/bin/mdjoin"
    launcher.parent.mkdir()
    launcher.write_text(LAUNCHER)
    for path in tree.rglob("*"):
        path.chmod(
            0o755
            if path.is_dir() or path == launcher or path.suffix == ".sh"
            else 0o644
        )


def build(kind):
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "tree"
        stage(tree, kind)
        if kind == "deb":
            (tree / "DEBIAN").mkdir(mode=0o755)
            (tree / "DEBIAN/control").write_text(f"""Package: {NAME}
Version: 2.0.0~preview1-1
Architecture: amd64
Maintainer: MultiDirectoryLab <MultiDirectoryLab@users.noreply.github.com>
Depends: python3 (>= 3.8)
Description: {DESCRIPTION}
""")
            subprocess.run(
                [
                    "dpkg-deb",
                    "--root-owner-group",
                    "-Zgzip",
                    "-z1",
                    "--build",
                    str(tree),
                    str(OUT),
                ],
                check=True,
            )
        else:
            spec = Path(tmp) / "mdjoin.spec"
            spec.write_text(f"""Name: {NAME}
Version: 2.0.0
Release: 0.1.preview
Summary: {DESCRIPTION}
License: LicenseRef-MultiDirectory
ExclusiveArch: x86_64
Requires: python3 >= 3.8
AutoReqProv: no
%global __os_install_post %{{nil}}
%description
{DESCRIPTION}
%install
mkdir -p %{{buildroot}}
cp -a {tree}/usr %{{buildroot}}/
%files
/usr/lib/mdjoin
/usr/bin/mdjoin
""")
            subprocess.run(
                [
                    "rpmbuild",
                    "-bb",
                    "--define",
                    "_topdir " + tmp,
                    "--define",
                    "_rpmdir " + str(OUT),
                    str(spec),
                ],
                check=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("format", choices=("deb", "rpm"))
    build(parser.parse_args().format)
