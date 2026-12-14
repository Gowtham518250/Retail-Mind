# Retail Mind AWS staging architecture rollout

## Scope and current-state evidence

This rollout is for the existing `RetailMindBackend` application and `retailmind-api-staging` environment in `ap-southeast-2`.

Current account inspection found:
- Elastic Beanstalk uses a single-instance environment with one `t3.small` EC2 instance.
- The VPC has three public subnets across three AZs and three isolated subnets used by the RDS subnet group.
- There are currently no NAT gateways.
- PostgreSQL 16.16 RDS is private and single-AZ; Redis 7.1 is a primary/replica Multi-AZ replication group.
- The application has a `/health/live` endpoint and runs FastAPI on port 8000 behind the Beanstalk web proxy.
- The existing EC2 instance profile is `aws-elasticbeanstalk-ec2-role`.

This PR contains infrastructure definitions only. It does not create, modify, or delete AWS resources.

## Stage A — HTTPS and horizontally scalable API

Template: `infrastructure/aws/retailmind-load-balanced-eb.yaml`

**Account prerequisite check (2026-12-14):** The target region currently has no issued or pending ACM certificates and the connected account has no Route 53 hosted zones. No ALB or HTTPS listener has been provisioned. A customer-controlled API DNS name and an issued ACM certificate in `ap-southeast-2` are still required before Stage A can be applied and the frontend can be cut over.

Before using the template:
1. Choose an API DNS name under a domain Retail Mind controls (for example `api.example.com`).
2. Request and validate an ACM certificate for that exact DNS name in `ap-southeast-2`.
3. Select at least two existing public subnets in distinct AZs. Confirm their route tables have an active Internet Gateway route.
4. Review and export the existing staging environment option settings before applying an update.
5. Validate the CloudFormation change set. The configuration template clones the existing environment by `EnvironmentId`, then overrides only load balancer, listener, health, network and scaling options.

The initial capacity defaults are 2 x `t3.small` and a maximum of 4 instances. These are starting values, not a capacity guarantee. CPU target scaling is configured at 65% scale-out / 30% scale-in; validate with load tests.

The current VPC has no NAT gateways and its non-public subnets have no default egress route. Therefore this initial configuration keeps application instances in public subnets (with Beanstalk-managed instance security groups) so deployments and external API calls continue to work. Do not open instance ingress directly to the internet; only the load balancer should reach the web process. A later security phase can migrate application instances to private subnets after NAT or the required VPC endpoints are designed and costed.

The HTTPS listener requires the supplied ACM certificate. Do not point the frontend at the API until the listener and target health checks are verified. Add the API DNS CNAME to the Beanstalk environment CNAME after validation. Configure the frontend `API_BASE_URL` build variable to `https://<api-domain>` only after DNS and TLS checks pass.

The default HTTP listener is disabled in this configuration so API traffic is HTTPS-only.

### Apply sequence

1. Create the CloudFormation stack that creates the Elastic Beanstalk configuration template.
2. Inspect the configuration template and all option settings.
3. Create a change set for the existing environment update and confirm it adds an Application Load Balancer and at least two instances.
4. Apply to staging only, then verify 443 certificate, `/health/live`, target health, login, token refresh, invoices, inventory, online orders and voice billing.
5. Set API DNS and frontend `API_BASE_URL` only after end-to-end verification.
6. Keep the previous environment configuration available for rollback.

**Known operational blocker:** a prior direct Beanstalk environment configuration update failed with `CloudFormation S3 Access Denied`. The live EB setting did not change. Resolve the Beanstalk/CloudFormation service-role access to its regional Beanstalk S3 configuration bucket before applying the environment configuration template. Do not broaden public S3 access to work around this error.

## Stage B — durable background work and persistent indexes

Template: `infrastructure/aws/retailmind-background-services.yaml`

### Deployment record — 2026-12-14

CloudFormation stack `retailmind-staging-background-services` in `ap-southeast-2` reached `CREATE_COMPLETE` with all 8 resources in `CREATE_COMPLETE`.

- Main queue: `retailmind-staging-background-services-BackgroundJobsQueue-hsHb2Uzz4RnM`
- DLQ: `retailmind-staging-background-service-BackgroundJobsDeadLetterQueue-HZD6Kj8LkR1V`
- Artifact bucket: `retailmind-staging-backgr-persistentartifactsbucke-5pmbarvdafyh`
- Worker role: `retailmind-staging-background-services-WorkerRole-OZbIifKnSmY0`
- Worker instance profile: `retailmind-staging-background-services-WorkerInstanceProfile-BPt3K3jfbBR1`

The existing web EC2 role has a producer policy limited to `sqs:SendMessage` and the artifact bucket prefixes. The dedicated worker role has queue receive/delete/visibility permissions. S3 public access block, AES256 encryption, bucket-owner-enforced ownership, versioning and the HTTPS-only bucket policy were verified. Both SQS queues use managed encryption and long polling; the main queue has a 300-second visibility timeout and a five-receive DLQ redrive policy.

**Application integration is not active yet:** no current API route has been switched to enqueue jobs, no worker process/EC2 environment is running, and the new S3 bucket has not yet received application artifacts. This infrastructure is ready for a separately tested application/worker integration PR.

Creates:
- An encrypted standard SQS queue with long polling and a 5-receive DLQ policy.
- A dedicated, stack-scoped CloudFormation execution role with a trust policy limited to this named staging stack; S3 and SQS permissions are restricted to the generated Retail Mind staging resource-name prefixes.
- Explicit Project, Environment and ManagedBy tags on created SQS, S3 and worker-role resources to satisfy the account's organization tag controls.
- An encrypted DLQ retaining failed jobs for 14 days.
- A private, encrypted, versioned S3 bucket for indexes, RAG source artifacts and job inputs/outputs.
- A least-privilege IAM policy attached to the existing Beanstalk EC2 role, scoped to this queue and the bucket prefixes `indexes/`, `rag/` and `jobs/`.

The queue is infrastructure only; this PR does not switch current synchronous features into background jobs or start a consumer process. The CloudFormation deployment must use the dedicated `RetailMindCloudFormationStagingExecutionRole` created during the staging rollout; do not execute the stack without that RoleARN because the account's temporary caller session can expire during resource provisioning. The existing Beanstalk web role receives send-only SQS access, while a separate EC2 worker role and instance profile receive consume permissions. A follow-up application PR must define job schemas, idempotency keys, retry policy, visibility extension, graceful shutdown, metrics and a dedicated worker process before business operations are routed through SQS. Producers must not enqueue raw credentials, payment details or large audio/document payloads; put large inputs in S3 and send object keys.

## Stage C — database high availability and connection management

Not automated by these templates. The existing RDS instance is stateful and contains business data.

Before changing it:
1. Verify recent automated backup and a restorable snapshot.
2. Confirm maintenance window and expected failover/restart behavior.
3. Assess Multi-AZ cost and regional availability.
4. Plan RDS Proxy with Secrets Manager-backed DB credentials and least-privilege IAM.
5. Run migration and connection-pool tests against staging before production.

Do not import or replace the existing database into a new CloudFormation stack as part of this change.

## Stage D — observability, security and performance validation

Before production cutover:
- Add CloudWatch alarms for ALB 5xx/target health, EC2 CPU, RDS CPU/connections/storage, Redis evictions/replication lag, and SQS age/depth/DLQ messages.
- Enable request correlation IDs and distributed tracing without logging passwords, access tokens, transcripts or payment secrets.
- Restrict SSH (prefer SSM Session Manager), apply WAF managed rules and rate-based controls at the public edge, and keep CloudTrail enabled.
- Benchmark login, invoice creation, inventory reads/writes, marketplace search, voice billing, and offline synchronization with realistic concurrent-user patterns.
- Record p50/p95/p99 latency, error rate, saturation, database pool wait, cache hit rate and SQS queue age.
- Test rollback, instance replacement, AZ interruption, Redis failover and RDS failover in staging.

## Cost and approval boundary

No resources are provisioned by this PR. Applying the load-balanced environment increases compute from one instance to at least two and creates an Application Load Balancer. SQS charges are request-based; S3 charges depend on stored objects and requests. Multi-AZ RDS and RDS Proxy are intentionally deferred to a separately costed change. Review current regional pricing and the AWS Pricing Calculator before deployment.
