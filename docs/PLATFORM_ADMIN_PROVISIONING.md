# Platform administrator provisioning

Platform-wide metrics are protected by an explicit row in `platform_admins`.
An `OWNER` JWT or a normal owner account is not sufficient, and application
registration/login flows never write this table.

## Grant access

A trusted database operator must first verify the person's identity and confirm
that the target account is an active owner. Then execute a parameterized
statement through the approved database administration channel:

```sql
INSERT INTO platform_admins (user_id, is_active)
SELECT id, TRUE
FROM user_details
WHERE lower(trim(email)) = lower(trim(:verified_admin_email))
  AND upper(trim(user_type)) = 'OWNER'
  AND is_active IS TRUE
ON CONFLICT (user_id)
DO UPDATE SET is_active = TRUE, revoked_at = NULL;
```

Check that exactly one expected account was affected. Do not expose this
operation through a public API, client app, owner dashboard, or self-service
registration flow.

## Revoke access

```sql
UPDATE platform_admins
SET is_active = FALSE, revoked_at = NOW()
WHERE user_id = :admin_user_id;
```

The guard checks membership on every protected request, so a revoked row is
denied without waiting for the JWT to expire.

The migration intentionally creates no administrator records. Access must be
granted through the reviewed operator process above.
