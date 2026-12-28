"""Encrypted PostgreSQL backups; restore rehearsal always uses an isolated DB.

Requires Docker Compose and restic on the VPS. Retention removes only expired
backup snapshots after successful verification. No production restore command.
Copy backup.password offline before use.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid


def run(args, **kwargs):
    process = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    if process.returncode:
        raise RuntimeError("{} failed with exit {} (inspect locally; do not publish credentials)".format(args[0], process.returncode))
    return process.stdout


def settings(bundle):
    env = dict(os.environ)
    for line in (bundle / "backup.env").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            if "REPLACE_" in value:
                raise ValueError("Configure backup.env before running backups")
            env[key] = value
    # Bundle may have been generated on Windows and copied to the Linux VPS.
    env["RESTIC_PASSWORD_FILE"] = str(bundle / "backup.password")
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "backup", "verify", "retention"))
    parser.add_argument("--bundle", required=True, type=Path)
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    env = settings(bundle)
    if args.command == "retention":
        # Preserve the existing application's seven-day backup-deletion promise.
        now = datetime.now(timezone.utc)
        verified = json.loads((bundle / "backup-verified.json").read_text(encoding="utf-8"))
        if now - datetime.fromisoformat(verified["verified_at"]) > timedelta(hours=24):
            raise ValueError("A successful recent restore rehearsal is required before retention")
        snapshots = json.loads(run(["restic", "snapshots", "--json", "--tag", "standin-postgres"], env=env))
        if not snapshots or max(snapshots, key=lambda s: s["time"])["id"] != verified["snapshot"]:
            raise ValueError("The newest backup must be restored successfully before retention")
        cutoff = now - timedelta(days=7)
        old = [s["id"] for s in snapshots if datetime.fromisoformat(s["time"].replace("Z", "+00:00")) < cutoff]
        if old:
            run(["restic", "forget", *old], env=env)
            run(["restic", "prune", "--max-unused", "0"], env=env)
        print("Seven-day backup retention checked; expired snapshots: {}.".format(len(old)))
        return
    if args.command == "init":
        run(["restic", "init"], env=env)
        print("Initialized encrypted offsite backup repository.")
        return
    if args.command == "backup":
        # Stable path gives restic one snapshot group while retaining file privacy.
        stage = bundle / "backup-stage"
        stage.mkdir(exist_ok=True)
        if os.name != "nt":
            stage.chmod(0o700)
        dump = stage / "standin.dump"
        if dump.exists():
            raise ValueError("A previous dump remains; inspect it before continuing")
        owns_dump = False
        try:
            fd = os.open(str(dump), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            owns_dump = True
            with os.fdopen(fd, "wb") as output:
                command = ["docker", "compose", "-f", str(bundle / "compose.json"), "exec", "-T", "postgres", "pg_dump", "-U", "standin", "-d", "standin", "-Fc", "--no-owner", "--no-acl"]
                process = subprocess.run(command, stdout=output, stderr=subprocess.PIPE)
                if process.returncode:
                    raise RuntimeError("pg_dump failed; backup not uploaded")
            with dump.open("rb") as stream:
                if stream.read(5) != b"PGDMP":
                    raise ValueError("Invalid PostgreSQL custom dump")
            paths = [str(dump), str(bundle / "compose.json"), str(bundle / "release.json"), str(bundle / "Caddyfile")]
            paths += [str(p) for p in bundle.glob("*.env")]
            paths += [str(bundle / name) for name in ("reviewed-init.py", "compose.trial.json", "compose.live.json", "compose.recovery.json", "images.json", "Caddyfile.production") if (bundle / name).is_file()]
            if (bundle / 'r2-compat').is_dir():
                paths.append(str(bundle / 'r2-compat'))
            if (bundle / 'releases').is_dir():
                paths.append(str(bundle / 'releases'))
            # Keep the recovery programs with their verified configuration.
            # This server directory contains code only; private bundles live elsewhere.
            scripts = Path(__file__).resolve().parent
            if scripts == Path('/opt/standin/deploy/vps'):
                paths.append(str(scripts))
            paths += [str(bundle / name) for name in ('recovery-images.tar.gz','recovery-images.json') if (bundle / name).is_file()]
            paths += [str(bundle / name) for name in ('object-copy-receipts.jsonl', 'initial-copy-verified.json',
                'inference-cache-verified.json', 'recovery-images-backup-verified.json') if (bundle / name).is_file()]
            run(["restic", "backup", "--tag", "standin-postgres", *paths], env=env)
            print("Encrypted offsite PostgreSQL backup completed. Restore verification precedes retention.")
        finally:
            # This is only the temporary dump created above, never the live DB.
            if owns_dump and dump.exists():
                dump.unlink()
        return
    snapshots = json.loads(run(["restic", "snapshots", "--json", "--tag", "standin-postgres"], env=env))
    if not snapshots:
        raise ValueError("No backup available to verify")
    snapshot = max(snapshots, key=lambda s: s["time"])
    dump_paths = [p for p in snapshot["paths"] if p.endswith("/standin.dump") or p.endswith("\\standin.dump")]
    if len(dump_paths) != 1:
        raise ValueError("Ambiguous backup dump path")
    name = "standin-restore-check-" + uuid.uuid4().hex[:12]
    container_started = False
    with tempfile.TemporaryDirectory(prefix="standin-restore-") as tmp:
        dump = Path(tmp) / "restore.dump"
        fd = os.open(str(dump), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            process = subprocess.run(["restic", "dump", snapshot["id"], dump_paths[0]], env=env, stdout=output, stderr=subprocess.PIPE)
            if process.returncode:
                raise RuntimeError("Failed to decrypt backup")
        try:
            database_image = json.loads((bundle / "compose.json").read_text(encoding="utf-8"))["services"]["postgres"]["image"]
            run(["docker", "run", "-d", "--name", name, "--network", "none", "--memory", "512m", "--cpus", "0.5", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", database_image])
            container_started = True
            import time
            for attempt in range(30):
                ready = subprocess.run(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if ready.returncode == 0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("Isolated restore database did not become ready")
            run(["docker", "exec", name, "createdb", "-U", "postgres", "restore_check"])
            with dump.open("rb") as source:
                run(["docker", "exec", "-i", name, "pg_restore", "-U", "postgres", "-d", "restore_check", "--no-owner", "--no-acl", "--exit-on-error"], stdin=source)
            result = run(["docker", "exec", name, "psql", "-U", "postgres", "-d", "restore_check", "-Atc", "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'"])
            if int(result) == 0:
                raise ValueError("Restored database contains no application tables")
            receipt = bundle / "backup-verified.json"
            fd = os.open(str(receipt), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump({"snapshot": snapshot["id"], "verified_at": datetime.now(timezone.utc).isoformat(),
                           "public_tables": int(result)}, output)
            print("Offsite snapshot restored successfully into an isolated disposable database.")
        finally:
            if container_started:
                run(["docker", "rm", "-f", "-v", name])


if __name__ == "__main__":
    main()
