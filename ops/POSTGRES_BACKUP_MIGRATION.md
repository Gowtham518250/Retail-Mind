# Retail Mind PostgreSQL backup and provider migration

## Scope and limitations

These scripts create a portable PostgreSQL custom-format logical dump, a separate
cluster-globals SQL file, and a SHA-256 manifest. They can copy artifacts to AWS
S3 and/or Google Drive through rclone. The restore script verifies the dump
against its manifest before invoking pg_restore.

This is an application-level logical backup, not continuous point-in-time
recovery (PITR). A dump captures a consistent snapshot, not writes committed
after that snapshot. Keep provider-native backups/PITR enabled. For low-loss
cutover, freeze writes for the final dump or configure replication/CDC.

Google Drive is an off-site copy, not a live database. XLSX exports are not
suitable as the migration backup because they do not preserve database schema,
constraints, indexes, sequences or transaction state.

## Requirements and configuration

Install PostgreSQL client tools (pg_dump, pg_dumpall, pg_restore), Python 3.11+,
and rclone. boto3 is already a backend dependency for S3 uploads.

Set these variables on the backup host using a protected secret file/secret
manager. Never commit credentials or rclone configuration to Git.

    PGHOST=database-host
    PGPORT=5432
    PGUSER=backup_user
    PGPASSWORD=secret-from-secret-manager
    PGDATABASE=retailmind
    BACKUP_S3_BUCKET=retailmind-encrypted-backups
    BACKUP_S3_PREFIX=postgres/daily
    BACKUP_DRIVE_REMOTE=gdrive:RetailMind/DatabaseBackups

At least one destination (S3 or Drive) is required. Configure rclone's Google
Drive remote interactively on the server. Use a restricted folder, MFA, least
privilege and encrypted storage. Prefer separate backup credentials from app
credentials. pg_dumpall --globals-only can require elevated privileges; if it
fails, arrange a DBA-managed roles export rather than granting superuser to the
application.

## Run and schedule backups

    python ops/backup_postgres.py

The script uploads a .dump, _globals.sql and .manifest.json. It retains local
artifacts if an upload fails. Add --keep-local to retain them after success.
Schedule this daily on a host that can reach PostgreSQL; do not run it on every
application request.

Example cron entry (use correct absolute paths and a protected env file):

    15 2 * * * . /etc/retailmind/backup.env && /opt/retailmind/.venv/bin/python /opt/retailmind/ops/backup_postgres.py >> /var/log/retailmind-backup.log 2>&1

Protect the environment file (chmod 600), alert on non-zero exit, enable S3
versioning and lifecycle retention, and monitor backup age.

## Restore to a new PostgreSQL provider

1. Provision a compatible PostgreSQL database and create an empty target DB.
2. Download the .dump and matching manifest from S3 or Drive.
3. Set PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE for the new target.
4. Verify the dump SHA-256 against backup_sha256 in the manifest.
5. Restore into the empty target:

    python ops/restore_postgres.py --backup retailmind_YYYYMMDDTHHMMSSZ.dump --manifest retailmind_YYYYMMDDTHHMMSSZ.manifest.json --confirm-target retailmind

6. Review the globals SQL manually and recreate only required roles/grants. Do
   not blindly apply source superuser roles to a managed provider.
7. Deploy the matching backend revision, run the expected Alembic migrations,
   and validate users, shops, invoices, payments, stock movements, Khata and
   sync cursors.
8. Run smoke tests and verify new-provider backups before switching traffic.
9. Keep the source database read-only until the new deployment is accepted.

The --clean option is destructive and should only be used on an approved target
after taking a separate backup. The restore script requires explicit target
confirmation and does not automatically apply cluster globals.

## Low-loss cutover checklist

1. Announce maintenance and stop write traffic and background workers.
2. Wait for in-flight transactions to finish.
3. Take a final dump, upload it and verify its checksum.
4. Restore and validate the new database.
5. Update the backend database secret and restart/deploy the backend.
6. Re-enable writes and monitor invoices, stock movements and sync.
7. Keep the old database read-only until acceptance checks pass.

A simple dump/restore cannot guarantee zero data loss while writes continue.
For near-zero downtime, configure PostgreSQL replication or a provider migration
service in advance.

## Operational checklist

- Alert on backup and upload failures.
- Verify checksums after each upload.
- Test restoration into an isolated database monthly.
- Retain multiple dated generations; never overwrite the only good backup.
- Encrypt data in transit and at rest; restrict access and document retention.
- Never put credentials, customer data, dumps or rclone config in Git.
