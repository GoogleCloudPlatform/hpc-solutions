# Cloud Batch MCP Server for Co-Scientist Workbench

A customer-hosted Model Context Protocol (MCP) server, deployed on Cloud Run in
your Google Cloud project, that lets Co-Scientist Workbench (CSW) agents run
parallel Cloud Batch jobs in that project. The agent reaches the server through
a Gemini Enterprise Custom MCP Server connector using Google as the OAuth
identity provider.

The server uses only the Python standard library (zero PyPI dependencies) and
runs on Google's distroless Python 3 image (`nonroot`).

For step-by-step deployment, OAuth setup, connector configuration, and
verification, see the [customer setup guide](docs/setup.md). For the companion
Gemini Enterprise connector skill uploaded alongside the server, see
[`skills/hpc_batch_mcp/SKILL.md`](skills/hpc_batch_mcp/SKILL.md).

## Architecture

1.  **Authentication and authorization:** For production deployments, deploy
    the Cloud Run service with `--ingress=internal-and-cloud-load-balancing`
    and `--no-invoker-iam-check` behind an external Application Load Balancer
    with Cloud Armor (restricting ingress ensures direct `*.run.app` requests
    cannot bypass the load balancer and Cloud Armor, which also rate-limits
    unauthenticated bearer-token floods that would otherwise trigger uncached
    HTTP 401 `tokeninfo` lookups; `--ingress=all` is only for quickstart and
    initial validation). Every MCP `POST /mcp` request, including `initialize`
    and `tools/list`, presents the caller's Google OAuth access token (`openid`
    and `email` scopes) as `Authorization: Bearer`. The server verifies the
    token with `oauth2.googleapis.com/tokeninfo` before reading the request
    body, checks that `azp` matches `ALLOWED_CLIENT_IDS`, confirms `email` is
    verified and unexpired, and requires the caller to match at least one of
    `ALLOWED_USERS`, `ALLOWED_DOMAINS` (verified via OpenID Connect `userinfo`
    `hd`), or `ALLOWED_GROUPS` (checked via the Cloud Identity Groups API,
    verifying active direct roles and falling back to direct membership lookup
    without nested groups on non-premium SKUs; use dedicated closed security
    groups so nested subgroups cannot hold non-member roles on the allowlisted
    group. Combined with the 5-minute token and group caches, access revocation
    after group removal can take up to 10 minutes).
2.  **Service-account execution:** After authorizing the caller, the server
    calls Cloud Batch, Cloud Storage, and Cloud Logging as its own Cloud Run
    runtime service account. End users do not need Cloud Batch IAM roles on the
    project.
3.  **Per-user isolation and guardrails:** Every job is labeled
    `created-via=hpc-mcp` and `requested-by=<user-label>` (a readable form of
    the email plus a SHA-256 hash suffix). Read, log, output, and cancel tools
    enforce job ownership and restrict storage access to `ALLOWED_BUCKETS` and
    each job's own per-user output prefix (`OUTPUT_URI`, anchored at
    `<allowed_output_prefix><user_hash>/<subpath>/<job_id>/` so `<user_hash>/`
    is always the first segment under the matched allowed output prefix). Always
    set separate `ALLOWED_INPUT_BUCKETS` and `ALLOWED_OUTPUT_BUCKETS` (each
    defaults to `ALLOWED_BUCKETS`, and the server logs a startup warning if they
    overlap or are unsplit) so `input_uri` is restricted to shared input
    locations plus the caller's own anchored `<user_hash>/` outputs (for
    multi-stage jobs), preventing callers from mounting another user's outputs
    at `$INPUT_DIR`. Setting `ALLOWED_IMAGE_PREFIXES` restricts container images
    and defaults `ALLOW_SCRIPTS` to `false` (set `ALLOW_SCRIPTS=true` explicitly
    if you also want to allow host `script` jobs alongside an image allowlist).
    Because all Batch VMs execute under a single shared `JOB_SERVICE_ACCOUNT`,
    per-user isolation is a control-plane guardrail in the MCP server rather
    than VM-to-VM isolation against arbitrary job code: scope each deployment to
    a mutually trusted cohort and use a separate Google Cloud project, buckets,
    and `JOB_SERVICE_ACCOUNT` for every mutually untrusted team. For untrusted
    inputs, prefer `ALLOWED_IMAGE_PREFIXES` with `ALLOW_SCRIPTS=false` and
    locked-down, non-shell `ENTRYPOINT` images because `ALLOW_SCRIPTS=true` and
    shell-entrypoint containers cannot display full multi-line code inside the
    110-byte `Program` permission-card row. Job VMs default to no external IP
    (`ALLOW_EXTERNAL_IP=false`, `noExternalIpAddress: true`) and no Cloud NAT.
4.  **Opt-in GPU jobs (off by default):** Administrators can allow specific
    on-demand (`STANDARD`) accelerator-optimized shapes via `GPU_MACHINE_TYPES`
    (`g2-standard-*` NVIDIA L4 and `a2-highgpu-*` NVIDIA A100 40GB; Spot GPUs,
    H100, and TPUs are out of scope). Enabling GPUs requires both
    `ALLOWED_IMAGE_PREFIXES` (container images only; host `script` jobs are
    rejected on GPU shapes) and an explicit `GPU_VM_IMAGE` (`cos` for no-NAT
    Container-Optimized OS, or `batch-debian` for non-privileged Batch Debian
    with Cloud NAT or external IP), and enforces `MAX_GPU_TASKS` (default `4`),
    `MAX_GPU_PARALLELISM` (default `2`), `MAX_RUN_SECONDS`, and optional
    `MAX_GPU_COST_USD`. GPU jobs configure `installGpuDrivers`, `accelerators`,
    `bootDisk` >= 100 GB, regional `allowedLocations`, and `--shm-size`, show
    the GPU and boot disk in the existing `Machine` permission-card row, and map
    Cloud Batch quota/stockout events to non-retrying agent hints. Under
    `GPU_VM_IMAGE=cos`, Cloud Batch Agent runs GPU containers with
    `--privileged` and overrides `ENTRYPOINT` (requiring a caller-supplied
    executable `command`). Because CPU and GPU jobs share `JOB_SERVICE_ACCOUNT`,
    buckets, and `ALLOWED_IMAGE_PREFIXES`, enabling GPUs widens the trust
    boundary of the entire deployment: keep deployments holding untrusted or
    regulated data GPU-disabled and isolate GPU workloads in a separate project,
    buckets, and `JOB_SERVICE_ACCOUNT`.

## Confirmation Modes

Both `submit_batch_job` and `cancel_batch_job` advertise `destructiveHint: true`,
and all tools enforce unknown-argument rejection (`additionalProperties: false`)
and the 44 KiB serialized-argument cap in **every** confirmation mode so extra
keys or oversized payloads cannot displace or blank permission-card fields.

-   **Chat mode (`CONFIRMATION_MODE=chat`, default):** Calling
    `submit_batch_job` or `cancel_batch_job` without `confirmation_token`
    validates parameters and returns a summary (with an estimated cost ceiling
    and optional pilot-based runtime/cost estimate via `pilot_job_id`) plus a
    15-minute stateless HMAC `confirmation_token` bound to the deployment
    settings, caller email, and exact arguments. Re-calling with the token
    executes the action. Because the token is returned in-band to the model,
    chat mode is a cooperative guard rather than an out-of-band boundary against
    prompt injection; for out-of-band human approval, set the connector's
    per-tool policy to **Ask** on `submit_batch_job` and `cancel_batch_job`.
-   **Platform mode (`CONFIRMATION_MODE=platform`):** Exposes read-only
    `preview_batch_job`, requires `confirmation_token`, `max_cost_usd`
    (`>= estimated_max_cost_usd`), and the 8 `card_fields` returned by
    `preview_batch_job` (`Estimate`, `Input`, `Machine`, `MaxCost`, `Output`,
    `Program`, `Tasks`, `TimeLimit`, passed verbatim as top-level arguments and
    bound in the token HMAC, sanitized to printable ASCII `0x20`–`0x7E`) on
    `submit_batch_job`, and runs `cancel_batch_job` in one call. Because Gemini
    Enterprise's permission card shows only the first 8 arguments sorted by raw
    key, the capitalized `card_fields` keys sort first so the card displays the
    input and output paths, task count, time limit, machine (plus GPU model,
    count, and boot disk size on GPU jobs), provisioning model, program,
    VM-time cost ceiling, and pilot estimate (including pilot mismatch/timeout
    warnings). Every configured `MACHINE_TYPES` and `GPU_MACHINE_TYPES` entry
    must have a known list price at startup. Only safe when the Workspace admin
    sets the connector's per-tool policy to **Ask** on `submit_batch_job` and
    `cancel_batch_job` (and **Allow** on the read tools, including
    `preview_batch_job`).

Set `CONFIRMATION_KEY` via Secret Manager using at least 32 random bytes (for
example `openssl rand -hex 32`; the server enforces a 16-character minimum) on
multi-instance or scale-to-zero Cloud Run deployments so all instances verify
the same tokens.

## Layout

-   `csw_batch_mcp/`: Python standard-library MCP server package (`config.py`,
    `auth.py`, `groups.py`, `jobs.py`, `confirm.py`, `tools.py`, `mcp.py`).
-   `tests/`: standard-library `unittest` suite per module (`python3 -m unittest
    discover -s tests -p '*_test.py'`).
-   `tools/smoke_test.py`: standard-library end-to-end MCP smoke test for a
    dedicated test deployment (submits two short billed Spot CPU jobs, or two
    on-demand GPU jobs with `--gpu`).
-   `Dockerfile`: distroless Python 3 image for `gcloud run deploy --source=.`.
-   [`docs/setup.md`](docs/setup.md): step-by-step customer deployment,
    connector setup, and verification guide.
-   [`skills/hpc_batch_mcp/`](skills/hpc_batch_mcp/SKILL.md): companion Gemini
    Enterprise connector skill (`SKILL.md` and `references/`) teaching pilot
    runs, confirmation handling, output paths, and no-internet container image
    rules.

## Support

This solution is maintained and released directly from
[`GoogleCloudPlatform/hpc-solutions`](https://github.com/GoogleCloudPlatform/hpc-solutions).

## License

Licensed under the Apache License, Version 2.0. See [`LICENSE`](../../LICENSE).
