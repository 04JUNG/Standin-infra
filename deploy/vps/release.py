#!/usr/bin/python3 -I
"""Forced command for two restricted, repository-specific SSH keys."""
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit

ROOT = Path("/opt/standin/runtime")
GROUPS = {"bff": ("bff",), "server": ("converter", "inference")}
RECIPES = {"bff": "Dockerfile", "inference": "Dockerfile", "converter": "Dockerfile.converter"}
MAX_SIZE = 128 * 1024**2


def parse(group, command):
    if group not in GROUPS:
        raise ValueError("Unknown repository")
    match = re.fullmatch(r"(build|deploy) ([0-9a-f]{40}) ([0-9a-f]{64})", command)
    if not match:
        raise ValueError("Expected operation, commit and checksum")
    return match.groups()


def receive(stream, path, checksum, services):
    digest = hashlib.sha256()
    with path.open("xb") as dest:
        while chunk := stream.read(1024**2):
            if dest.tell() + len(chunk) > MAX_SIZE:
                raise ValueError("Archive too large")
            dest.write(chunk)
            digest.update(chunk)
    if digest.hexdigest() != checksum:
        raise ValueError("Archive checksum mismatch")
    # The host never extracts the source. Only Docker receives this build context.
    required = {RECIPES[s] for s in services}
    total = 0
    with tarfile.open(path, "r:gz") as archive:
        for n, item in enumerate(archive):
            name = PurePosixPath(item.name)
            total += item.size
            if (n > 30000 or total > 512 * 1024**2 or name.is_absolute()
                    or ".." in name.parts or ".git" in name.parts or name.name == ".env"
                    or not (item.isfile() or item.isdir())):
                raise ValueError("Unsafe build context")
            if item.isfile():
                required.discard(item.name)
    if required:
        raise ValueError("Incomplete build context")


def command(*args, stdin=None, timeout=120):
    # Keep renderer errors and application output out of public Actions logs.
    return subprocess.run(args, check=True, cwd=ROOT, timeout=timeout,
                          stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT).stdout


def compose(group, config, *args):
    overlay = "compose.live.json" if group == "bff" else "compose.trial.json"
    return command("docker", "compose", "-f", str(config), "-f", overlay, *args, timeout=1100)


def check_storage():
    settings = dict(line.split("=", 1) for line in (ROOT / "storage.env").read_text().splitlines()
                    if "=" in line and not line.startswith("#"))
    url = urlsplit(settings.get("AWS_ENDPOINT_URL_S3", ""))
    if not (url.scheme == "https" and (url.hostname or "").endswith(".r2.cloudflarestorage.com")
            and settings.get("AWS_ACCESS_KEY_ID") and settings.get("AWS_SECRET_ACCESS_KEY")):
        raise ValueError("R2 endpoint or credentials unavailable")


def build(service, sha, archive):
    print(f"Building {service} {sha}", flush=True)
    iid = archive.with_name(f"{service}.id")
    with archive.open("rb") as context:
        command("docker", "build", "--platform", "linux/amd64", "-f", RECIPES[service],
                "--build-arg", f"DEPLOYMENT_VERSION={sha}", "--iidfile", str(iid), "-",
                stdin=context, timeout=2100)
    # Retrying even the same commit must never overwrite the running image tag.
    image = iid.read_text().strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Missing Docker image ID")
    tag = f"standin-contabo/{service}:{sha}-{image[7:23]}"
    command("docker", "tag", image, tag)
    return tag


def start(group, config):
    compose(group, config, "up", "-d", "--pull", "never", "--no-deps", "--wait",
            "--wait-timeout", "900", *GROUPS[group])
    for service in GROUPS[group]:
        container = compose(group, config, "ps", "-q", service).decode().strip()
        if command("docker", "inspect", "-f", "{{.State.Health.Status}}", container).strip() != b"healthy":
            raise RuntimeError("Failed container health check")


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, path)


def release(group, sha, archive, activate):
    config = ROOT / "compose.json"
    original = config.read_bytes()
    candidate = json.loads(original)
    check_storage()
    for service in GROUPS[group]:
        spec = candidate["services"][service]
        spec["image"] = build(service, sha, archive)
        spec["environment"]["DEPLOYMENT_VERSION"] = sha
    next_file = ROOT / ".compose.next.json"
    try:
        atomic_write(next_file, (json.dumps(candidate, indent=2) + "\n").encode())
        compose(group, next_file, "config", "-q")
        if not activate:
            print("Build and Compose validation passed. No services changed.")
            return
        snapshots = ROOT / "releases"
        snapshots.mkdir(mode=0o700, exist_ok=True)
        # Store source with the private recovery bundle for rebuilding after a host loss.
        saved = snapshots / f"{group}.tar.gz"
        atomic_write(snapshots / f"{group}.previous.json", original)
        os.replace(next_file, config)
        try:
            start(group, config)
            os.replace(archive, saved)
        except BaseException:
            print("Restoring previous configuration and images", flush=True)
            atomic_write(config, original)
            start(group, config)
            raise
    finally:
        next_file.unlink(missing_ok=True)


def main():
    os.umask(0o077)
    group = sys.argv[1]
    action, sha, digest = parse(group, os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        path = Path(tmp) / "context.tar.gz"
        receive(sys.stdin.buffer, path, digest, GROUPS[group])
        with (ROOT / ".deployment.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            release(group, sha, path, action == "deploy")
    print(f"{action} finished for {group} at {sha}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Diagnostic output stays on the host and is readable only by its administrator.
        with (ROOT / ".deployment-error.log").open("wb") as log:
            log.write((str(error) + "\n").encode())
            log.write(getattr(error, "stdout", None) or b"")
        sys.exit("Deployment failed. Check the private Contabo deployment log.")
