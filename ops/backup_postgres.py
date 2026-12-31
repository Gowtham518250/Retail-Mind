#!/usr/bin/env python3
"""Create a portable PostgreSQL custom-format backup and copy it off-site."""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def run(command: list[str]) -> None:
    subprocess.run(command, check=True)

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=os.getenv("BACKUP_LOCAL_DIR", "/var/backups/retailmind"))
    parser.add_argument("--s3-bucket", default=os.getenv("BACKUP_S3_BUCKET"))
    parser.add_argument("--s3-prefix", default=os.getenv("BACKUP_S3_PREFIX", "retailmind/postgres"))
    parser.add_argument("--drive-remote", default=os.getenv("BACKUP_DRIVE_REMOTE"),
                        help="Configured rclone destination, e.g. gdrive:RetailMind/Postgres")
    parser.add_argument("--keep-local", action="store_true")
    args = parser.parse_args()
    missing = [name for name in ("PGHOST", "PGUSER", "PGDATABASE") if not os.getenv(name)]
    if missing:
        parser.error("Missing PostgreSQL environment variables: " + ", ".join(missing))
    if not args.s3_bucket and not args.drive_remote:
        parser.error("Configure at least one destination: S3 or Google Drive")
    if args.drive_remote and not shutil.which("rclone"):
        parser.error("rclone is required when Google Drive destination is configured")
    if args.s3_bucket:
        try:
            import boto3
        except ImportError:
            parser.error("Install boto3 to upload backups to S3")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    database = os.environ["PGDATABASE"]
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    dump = output_dir / f"{database}_{timestamp}.dump"
    globals_file = output_dir / f"{database}_{timestamp}_globals.sql"
    manifest_file = output_dir / f"{database}_{timestamp}.manifest.json"
    try:
        # libpq reads PG* variables; passwords are not placed in process arguments.
        run(["pg_dump", "--format=custom", "--compress=6", "--file", str(dump)])
        run(["pg_dumpall", "--globals-only", "--file", str(globals_file)])
        payload = {
            "database": database,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "format": "pg_dump custom",
            "pg_dump_version": subprocess.check_output(["pg_dump", "--version"], text=True).strip(),
            "backup_file": dump.name,
            "backup_sha256": sha256_file(dump),
            "globals_file": globals_file.name,
            "globals_sha256": sha256_file(globals_file),
        }
        manifest_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        if args.s3_bucket:
            import boto3
            client = boto3.client("s3")
            for path in (dump, globals_file, manifest_file):
                key = "/".join(x for x in (args.s3_prefix.strip("/"), path.name) if x)
                client.upload_file(str(path), args.s3_bucket, key,
                                   ExtraArgs={"ServerSideEncryption": "AES256"})
                print(f"Uploaded s3://{args.s3_bucket}/{key}")
        if args.drive_remote:
            remote = args.drive_remote.rstrip("/")
            for path in (dump, globals_file, manifest_file):
                run(["rclone", "copyto", str(path), f"{remote}/{path.name}", "--retries", "3"])
                print(f"Uploaded Google Drive object {path.name}")
        print(json.dumps(payload, indent=2))
        if not args.keep_local:
            for path in (dump, globals_file, manifest_file):
                path.unlink(missing_ok=True)
        return 0
    except Exception as exc:
        print(f"BACKUP FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"Local recovery files, if created, retained in {output_dir}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
