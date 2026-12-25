"""Start a disposable QEMU guest from a vendor cloud image and an SSH public key."""
import argparse
import json
import re
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("image", type=Path)
    parser.add_argument("public_key", type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--workspace", type=Path, default=Path.home() / ".cache/mdjoin-vms")
    parser.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,14}", args.name) or not 1024 <= args.port <= 65535:
        parser.error("Use a unique Linux hostname of at most 15 characters and a local port")
    image = args.image.resolve(strict=True)
    key = args.public_key.read_text().strip()
    if not key.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")) or "\n" in key:
        parser.error("An SSH public key is required")
    workspace = args.workspace.resolve()
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    guest = workspace / args.name
    guest.mkdir(mode=0o700)
    disk = guest / "disk.qcow2"
    seed = guest / "seed.img"
    fmt = json.loads(subprocess.check_output(["qemu-img", "info", "--output=json", str(image)]))["format"]
    subprocess.run(["qemu-img", "create", "-f", "qcow2", "-F", fmt, "-b", str(image), str(disk), "12G"], check=True)
    user_data = guest / "user-data"
    user_data.write_text("#cloud-config\n" + json.dumps({
        "hostname": args.name,
        "ssh_pwauth": False,
        "users": [{"name": "mdjtest", "shell": "/bin/bash", "lock_passwd": True,
                   "sudo": "ALL=(ALL) NOPASSWD:ALL", "ssh_authorized_keys": [key]}],
    }) + "\n")
    meta_data = guest / "meta-data"
    meta_data.write_text(f"instance-id: {args.name}\nlocal-hostname: {args.name}\n")
    subprocess.run(["cloud-localds", str(seed), str(user_data), str(meta_data)], check=True)
    subprocess.run([
        "qemu-system-x86_64", "-accel", args.accel, "-cpu",
        "host" if args.accel == "kvm" else "max", "-m", "2048", "-smp", "2",
        "-display", "none", "-daemonize", "-pidfile", str(guest / "pid"),
        "-serial", "file:" + str(guest / "console.log"),
        "-drive", f"file={disk},format=qcow2,if=virtio",
        "-drive", f"file={seed},format=raw,if=virtio,readonly=on",
        "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{args.port}-:22",
    ], check=True)
    print(f"SSH port {args.port}, cloud-init user mdjtest, console {guest / 'console.log'}")


if __name__ == "__main__":
    main()
