"""Run the Python suite in isolated distro containers."""
import argparse
import shlex
import subprocess
from pathlib import Path

IMAGES = {
    "debian": ("debian:12", "apt-get"),
    "ubuntu": ("ubuntu:24.04", "apt-get"),
    "fedora": ("fedora:43", "dnf"),
    "rocky": ("rockylinux:9", "dnf"),
    "almalinux": ("almalinux:9", "dnf"),
    "centos": ("quay.io/centos/centos:stream9", "dnf"),
    "rhel": ("registry.access.redhat.com/ubi9/ubi:latest", "dnf"),
    "altlinux": ("alt:p11", "apt-get"),
    "astra": ("registry.astralinux.ru/library/astra/ubi18:1.8", "apt-get"),
    "astra-ce": (None, "apt-get"),
    "redos": ("registry.red-soft.ru/ubi8/ubi:8.0.3-261208", "dnf"),
}
ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("distros", nargs="*")
    parser.add_argument("--image", action="append", default=[], metavar="DISTRO=IMAGE")
    parser.add_argument("--engine", default="docker")
    parser.add_argument("--keep", metavar="PREFIX", help="Keep containers named PREFIX-DISTRO")
    args = parser.parse_args()
    engine = shlex.split(args.engine)
    overrides = dict(item.split("=", 1) for item in args.image)
    results = {}
    for distro in args.distros or IMAGES:
        image, manager = IMAGES[distro]
        image = overrides.get(distro, image)
        if not image:
            results[distro] = "image required"
            continue
        install = f"{manager} install -y python3 openssl"
        if manager == "apt-get":
            install = "apt-get update && " + install
        command = "(command -v python3 && command -v openssl || { " + install + "; }) && python3 -m mdjoin install --dry-run && python3 -m unittest discover -s tests"
        lifetime = ["--name", args.keep + "-" + distro] if args.keep else ["--rm"]
        print(f"Running {distro} ({image})", flush=True)
        results[distro] = subprocess.call(
            engine + ["run"] + lifetime + [ "-v", f"{ROOT}:/project:ro", "-w", "/project",
                           "-e", "PYTHONDONTWRITEBYTECODE=1", image, "sh", "-ec", command]
        )
    for distro, result in results.items():
        print(f"{distro}: {result}")
    return int(any(results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
