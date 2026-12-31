#!/usr/bin/env python3
"""Verify and restore a PostgreSQL custom-format backup into a target database."""
from __future__ import annotations
import argparse, hashlib, json, os, subprocess, sys
from pathlib import Path

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--clean", action="store_true", help="Destructively drop existing objects before restore")
    parser.add_argument("--confirm-target", help="Must exactly match PGDATABASE")
    args = parser.parse_args()
    missing = [name for name in ("PGHOST", "PGUSER", "PGDATABASE") if not os.getenv(name)]
    if missing:
        parser.error("Missing PostgreSQL environment variables: " + ", ".join(missing))
    target = os.environ["PGDATABASE"]
    if args.confirm_target != target:
        parser.error(f"Pass --confirm-target {target!r} to confirm the destination database")
    dump, manifest_path = Path(args.backup), Path(args.manifest)
    if not dump.is_file() or not manifest_path.is_file():
        parser.error("Backup or manifest file does not exist")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not manifest.get("backup_sha256") or sha256_file(dump) != manifest["backup_sha256"]:
        parser.error("Backup SHA-256 does not match manifest; refusing restore")
    command = ["pg_restore", "--exit-on-error", "--no-owner"]
    if args.clean:
        command += ["--clean", "--if-exists"]
    command += ["--dbname", target, str(dump)]
    try:
        subprocess.run(command, check=True)
        print(f"Restore completed into {target!r}. Review roles, run migrations and validate application data before cutover.")
        return 0
    except subprocess.CalledProcessError as exc:
        print(f"RESTORE FAILED with exit code {exc.returncode}", file=sys.stderr)
        return exc.returncode or 1

if __name__ == "__main__":
    raise SystemExit(main())
