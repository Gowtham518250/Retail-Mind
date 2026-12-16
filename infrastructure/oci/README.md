# Retail Mind — OCI deployment foundation

This directory adds a **separate OCI deployment path** for the existing FastAPI application. It does not replace the current AWS/Render deployment, alter production DNS, or migrate customer data.

## Architecture

- OCI Ampere A1 VM (Arm64): one Docker Compose host for the initial six-month zero-cost-first deployment.
- FastAPI: the existing `Dockerfile`, `production_app:app` entry point, and existing production boot logic.
- PostgreSQL 16: persistent Docker volume; a separate non-superuser application role is created on first database initialization.
- Redis 7: password-protected, persistent volume, not exposed to the public network.
- Cloudflare Tunnel: optional Compose profile; sends public API traffic to the API container without opening inbound HTTP/HTTPS ports on the VM.
- OCI Object Storage: destination for encrypted PostgreSQL backups.

The initial topology is deliberately a **single API instance and one Gunicorn worker**. `production_app.py` starts the attendance auto-checkout scheduler during application startup; do not scale API replicas or Gunicorn workers until scheduler ownership/leader election is confirmed and tested. This small Always Free VM is a starting environment, not a verified 100,000-concurrent-user deployment.

## OCI VM setup

1. In the OCI Console, use your tenancy's **home region** and check that the selected resources are marked **Always Free eligible** before creating them.
2. Select Ubuntu 24.04 LTS Arm64 and shape `VM.Standard.A1.Flex`. Keep total allocation within the documented Always Free allowance (up to 2 OCPUs and 12 GB memory across A1 instances). Availability is region/capacity dependent; do not switch to a paid shape if free capacity is unavailable.
3. Use a modest boot volume and stay within the account's Always Free storage allowance. Review the cost estimate before confirming.
4. Create a public IP for the VM if required for SSH. Allow TCP 22 only from your current trusted admin IP. Do **not** add public inbound rules for PostgreSQL (5432), Redis (6379), or the API (10000). The optional Cloudflare Tunnel is outbound.
5. SSH to the Ubuntu VM, clone this repository, and check out the branch containing this directory. Run:

   ```bash
   sudo bash infrastructure/oci/bootstrap-ubuntu.sh
   ```

   Log out and back in after the bootstrap adds your Linux user to the Docker group.

## Configure secrets

From the repository root:

```bash
cp infrastructure/oci/.env.oci.example .env.oci
cp infrastructure/oci/.env.oci.app.example .env.oci.app
chmod 600 .env.oci .env.oci.app
python3 -c "import secrets; print(secrets.token_urlsafe(36))"
```

Generate separate random values for the PostgreSQL admin password, PostgreSQL application password, Redis password, JWT `SECRET_KEY`, and `OTP_HASH_SECRET`. Use URL-safe generated values for the database/Redis passwords and copy the same database and Redis passwords into their matching application URLs.

In `.env.oci.app`:
- Keep the DB host as `db`.
- Keep `?sslmode=disable` only for this private same-host Docker network. The application's current URL normalizer otherwise defaults to `sslmode=require`; this explicit private-network setting prevents a TLS handshake failure with the local container. Never use this setting for an external database.
- Replace every `example.invalid` hostname with the actual frontend/API hostnames.
- Add the real provider credentials required by enabled features (email/OTP, AI, payments, Firebase) using the secure environment file. Do not put secret values in GitHub, issue comments, or this repository.

The Compose file passes only `.env.oci.app` to the API. PostgreSQL admin credentials remain in the infrastructure environment and are not passed to the API container.

## Deploy the application

The deployment script validates both environment files, verifies that the API database URL targets this isolated Compose PostgreSQL service (not the existing Render/AWS production DB), starts PostgreSQL/Redis, builds the existing application image, runs the existing `predeploy_db.py` migration/compatibility checks, and starts one API instance:

```bash
bash infrastructure/oci/deploy.sh
```

The API is bound to `127.0.0.1:10000` on the VM. It is **not publicly reachable** until the Cloudflare Tunnel is configured. Check:

```bash
docker compose --project-name retailmind --env-file .env.oci \
  -f infrastructure/oci/compose.yaml ps
curl -fsS http://127.0.0.1:10000/health/ready
```

## Cloudflare ingress

The connected Cloudflare account must first contain the custom domain/zone you intend to use. Then:

1. Create a named Cloudflare Tunnel in the Cloudflare dashboard.
2. Add a published hostname such as `api.your-domain` with service URL `http://api:10000` on the same Compose network.
3. Copy the tunnel token into `CLOUDFLARE_TUNNEL_TOKEN` in `.env.oci`.
4. Start only the optional edge profile:

   ```bash
   docker compose --project-name retailmind --env-file .env.oci \
     -f infrastructure/oci/compose.yaml --profile edge up -d cloudflared
   ```

5. Verify HTTPS, the API readiness endpoint, CORS, and the mobile app's API URL before directing customers to the new hostname.

Do not cache authenticated or tenant-specific API responses at the CDN. Cache only public/static assets and explicitly safe public catalogue responses. Never cache OTP, authentication, invoices, orders, khata, payments, or inventory writes.

## Encrypted off-host backups

1. Create a private OCI Object Storage bucket (for example, `retailmind-db-backups`) in the chosen compartment.
2. Create a Dynamic Group matching only the Retail Mind VM(s).
3. Add a least-privilege IAM policy allowing that Dynamic Group to manage objects **only in the named backup bucket**. Do not grant tenancy-wide object administration.
4. Install the OCI CLI on the VM and configure instance-principal authentication for the backup command.
5. Install `age` and generate an age key pair. Keep the **private key offline**; put only the public recipient (the `age1...` value) in `BACKUP_AGE_RECIPIENT` in `.env.oci`.
6. Set `OCI_NAMESPACE` and `OCI_BACKUP_BUCKET`, then test:

   ```bash
   bash infrastructure/oci/backup.sh
   ```

7. Confirm the encrypted object exists in OCI Object Storage and perform a restore drill into a separate test database before any production cutover. Schedule the backup script daily only after the manual upload and restore are verified.

The backup script fails closed if the bucket, namespace, age recipient, or OCI CLI is missing. It does not silently treat a local-only dump as a completed backup.

## Safe migration and cutover order

1. Deploy this stack with test/staging data first.
2. Verify the API readiness endpoint, email/OTP, login/session refresh, shop/tenant isolation, inventory, invoice/khata, offline sync, voice billing, payment callbacks, and customer/owner/worker roles.
3. Create an encrypted backup of the existing production PostgreSQL database and test restoration into this OCI database before any traffic switch.
4. Compare important table counts and business totals; run cross-shop leakage tests and the production validation suite.
5. Plan a controlled write-freeze for the final data copy, verify the final restore, and keep the old deployment available for rollback.
6. Change Cloudflare hostname routing and Flutter API base URLs only after all smoke tests pass. Keep a rollback route to the previous origin until the new service is stable.

**Do not point this stack at the current production DATABASE_URL. Do not run migration scripts against the existing database from this new environment. Do not remove the old deployment or its backups until the rollback window is complete.**

## Capacity and cost notes

- Always Free availability and limits are determined by the OCI tenancy/home region. Confirm the Console's Always Free eligibility and the estimated cost before creating each resource. Free capacity can be unavailable.
- A single A1 VM is not high availability. A VM outage also affects the local PostgreSQL and Redis containers; off-host encrypted backups and tested restores are mandatory.
- Cloudflare improves edge delivery and protects the origin path; it does not increase FastAPI or PostgreSQL compute capacity.
- Keep `WEB_CONCURRENCY=1` and one API replica initially. Measure CPU, memory, DB connections, latency and error rates before changing pool/worker limits.
- This deployment is a safe baseline, not a performance claim or a guarantee for 100,000 concurrent users.

## Files

- `compose.yaml`: isolated PostgreSQL, Redis, API and optional Cloudflare Tunnel.
- `initdb/10-create-app-role.sql`: creates the non-superuser application DB role on a fresh volume.
- `bootstrap-ubuntu.sh`: installs Docker/Compose and age on Ubuntu.
- `deploy.sh`: guarded deployment and readiness check.
- `backup.sh`: encrypted PostgreSQL backup to OCI Object Storage.
- `.env.oci.example` / `.env.oci.app.example`: templates only; never commit generated environment files.
