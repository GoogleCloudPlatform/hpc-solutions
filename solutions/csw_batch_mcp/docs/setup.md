# Cloud Batch MCP Server for Gemini Enterprise: Setup Guide

The Cloud Batch Model Context Protocol (MCP) server is a customer-hosted Cloud
Run service deployed in your Google Cloud project so Gemini Enterprise users can
run parallel Cloud Batch jobs through it. The server calls Cloud Batch, Cloud
Storage, and Cloud Logging as its own runtime service account, while users sign
in with an identity-only OAuth token (`openid email`) and need no Google Cloud
IAM roles for the Batch MCP server itself (Section 2 covers recommended end-user
IAM if you also enable the Cloud Storage connector). Access is limited to an
admin-chosen Google Group (or allowlist of users or domains), and once Section
5's **Ask** policy is configured, every job submission or cancellation requires
explicit approval from a person on a confirmation card.

## 1. Before you begin

One administrator can complete the full setup if they hold three permissions:

-   **Google Cloud project Owner** on the dedicated HPC project (plus
    organization Access Context Manager Admin if configuring optional VPC-SC in
    Section 7).
-   **Google Workspace Super Admin** (needed only to assign the Groups Reader
    role if you allow access by Google Group).
-   **Gemini Admin Console Admin** (to add the connector, upload the skill,
    configure per-tool policies, and turn off the Google Cloud CLI connector for
    HPC users).

Choose these values before you start:

| Value | Example | Purpose |
| --- | --- | --- |
| `PROJECT_ID` | `acme-hpc` | Dedicated Google Cloud project for the server and Cloud Batch jobs |
| `PROJECT_NUMBER` | from `gcloud projects describe` | Project number (needed for optional VPC Service Controls in Section 7) |
| `POLICY_ID` | Access Context Manager policy ID | Organization access policy ID (needed for optional VPC-SC in Section 7) |
| `REGION` | `us-central1` | Region for Cloud Run, Cloud Batch, buckets, and subnet |
| `HPC_GROUP` | `hpc-users@example.com` | Dedicated closed Google Group whose members may use the server |
| `IN_BUCKET`, `OUT_BUCKET` | `acme-hpc-in`, `acme-hpc-out` | Cloud Storage buckets for job inputs and per-user outputs |
| `NETWORK`, `SUBNET` | `hpc-net`, `hpc-jobs` | VPC network and subnet with Private Google Access (skip only if job VMs use external IPs) |

Export them once in your shell:

```bash
export PROJECT_ID=acme-hpc
export PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" \
  --format='value(projectNumber)')
export REGION=us-central1
export NETWORK=hpc-net
export SUBNET=hpc-jobs
export IN_BUCKET=acme-hpc-in
export OUT_BUCKET=acme-hpc-out
export HPC_GROUP=hpc-users@example.com
export JOB_SA="hpc-job@${PROJECT_ID}.iam.gserviceaccount.com"
export RUN_SA="hpc-mcp@${PROJECT_ID}.iam.gserviceaccount.com"
```

Decide the following options up front. For preview and production deployments,
enforce these baseline guardrails:

-   **Trusted cohorts only:** Scope each deployment to a single team or
    mutually trusted cohort. Because all Batch VMs run under one shared
    `JOB_SERVICE_ACCOUNT`, provision a separate Google Cloud project, input and
    output buckets, and `JOB_SERVICE_ACCOUNT` for every mutually untrusted team.
-   **Mandatory Ask policy:** Require **Ask** on `submit_batch_job` and
    `cancel_batch_job` in Gemini Admin Console (Section 5) before opening access
    to end users. Both write tools advertise `destructiveHint: true`.
-   **No external IP and no Cloud NAT:** Keep `ALLOW_EXTERNAL_IP=false` (the
    default) on a Private Google Access subnet and keep Cloud NAT off so job VMs
    cannot reach the public internet.
-   **Split input and output buckets:** Always set separate
    `ALLOWED_INPUT_BUCKETS` and `ALLOWED_OUTPUT_BUCKETS` (Section 4) so callers
    cannot mount other users' outputs as `$INPUT_DIR`. The server logs a startup
    warning whenever input and output locations overlap or are unsplit.
-   **Script and shell-entrypoint risk:** Gemini Enterprise's permission card
    truncates the `Program` field at 110 bytes, so `ALLOW_SCRIPTS=true` or
    container images with shell entrypoints (`bash`/`sh`) cannot display full
    multi-line scripts on the approval card and are high-risk for untrusted-data
    workloads. For untrusted inputs, set `ALLOWED_IMAGE_PREFIXES` with
    `ALLOW_SCRIPTS=false` and use locked-down, non-shell `ENTRYPOINT` images
    (Section 2).

Additional deployment choices:

-   **External IPs vs. Private Google Access:** Recommended: run job VMs without
    external IPs (`ALLOW_EXTERNAL_IP=false`, the default) on an existing or new
    subnet with Private Google Access. Set `ALLOW_EXTERNAL_IP=true` only if jobs
    should use the default network with public internet access.
-   **Cloud NAT:** Optional and recommended off. Adding Cloud NAT lets jobs
    install packages (`pip`, `apt-get`, `conda`) and pull public images, which
    also opens agent-written job scripts to the public internet.
-   **Container images:** Without Cloud NAT, use Batch's default VM image,
    private Artifact Registry images (`roles/artifactregistry.reader` granted to
    `hpc-job`; optional `ALLOWED_IMAGE_PREFIXES`, which defaults
    `ALLOW_SCRIPTS=false` unless you explicitly set `ALLOW_SCRIPTS=true`), or
    cached `mirror.gcr.io` images.
-   **Group vs. users/domain:** Recommended: allowlist a dedicated closed Google
    Group (`ALLOWED_GROUPS`), which requires Workspace Groups Reader (Section
    3). Alternatively, skip Section 3 and use `ALLOWED_USERS` or
    `ALLOWED_DOMAINS`.
-   **One approval card vs. two:** Recommended: one card
    (`CONFIRMATION_MODE=platform`, 8 tools; requires setting the **Ask** policy
    in Section 5 before opening end-user access). Omit it to stay on the default
    `chat` mode (7 tools, cooperative in-chat `"yes"` confirmation — no cards
    until Section 5's Ask policy is set, or two cards plus chat `"yes"` when Ask
    is set).
-   **Load balancer and VPC Service Controls:** Start with the Cloud Run URL and
    verify end to end first (Section 6), then add an external Application Load
    Balancer with Cloud Armor and a VPC-SC perimeter in dry-run mode (Section
    7).

## 2. Google Cloud checklist

Run these steps once in `PROJECT_ID`:

| Setting | Action |
| --- | --- |
| **APIs** | Enable Batch, Cloud Run, Compute, IAM, Logging, Storage, Secret Manager, Cloud Identity, Cloud Build, and Artifact Registry. |
| **Network** | Required unless `ALLOW_EXTERNAL_IP=true`. Reuse a subnet with Private Google Access or create one (keep Cloud NAT off per Section 1). |
| **Buckets** | Create input and output buckets in `$REGION` with uniform bucket-level access. |
| **Job service account (`hpc-job`)** | Create `hpc-job` and grant `roles/batch.agentReporter` and `roles/logging.logWriter` on the project, `roles/storage.objectViewer` on `gs://$IN_BUCKET`, `roles/storage.objectUser` on `gs://$OUT_BUCKET`, and `roles/artifactregistry.reader` on any private Artifact Registry repo. |
| **Runtime service account (`hpc-mcp`)** | Create `hpc-mcp` and grant `roles/batch.jobsEditor` and `roles/logging.viewer` on the project, `roles/iam.serviceAccountUser` on `hpc-job` only (not the project), and `roles/storage.objectViewer` on both buckets. Grant no other project or bucket roles. |
| **End-user IAM (recommended)** | For Section 5's Cloud Storage connector, grant `group:$HPC_GROUP` `roles/mcp.toolUser` on `$PROJECT_ID` and `roles/storage.objectViewer` on non-regulated input buckets (omit end-user read IAM on regulated-data buckets). |
| **Confirmation key (Secret Manager)** | Store a random 32-byte key (minimum 16 printable bytes) as `hpc-mcp-confirmation-key` and grant `roles/secretmanager.secretAccessor` to `hpc-mcp`. |
| **OAuth web client** | In **Google Auth Platform** (**APIs & Services** → **OAuth consent screen**), set audience to **Internal** and add only `openid` and `.../auth/userinfo.email`. Create a **Web application** client with redirect URI `https://vertexaisearch.cloud.google.com/oauth-redirect`, export `CLIENT_ID`, and keep the secret for Section 5 only. |

### Copy-paste commands

**APIs** (Cloud Build and Artifact Registry are used by
`gcloud run deploy --source=.` and for job container images):

```bash
gcloud services enable --project="$PROJECT_ID" \
  batch.googleapis.com run.googleapis.com compute.googleapis.com \
  iam.googleapis.com logging.googleapis.com storage.googleapis.com \
  secretmanager.googleapis.com cloudidentity.googleapis.com \
  cloudbuild.googleapis.com artifactregistry.googleapis.com
```

**Network** (job VMs get `noExternalIpAddress: true` and reach Google APIs
through Private Google Access; skip only if reusing an existing subnet with
Private Google Access or setting `ALLOW_EXTERNAL_IP=true`):

```bash
gcloud compute networks create "$NETWORK" --project="$PROJECT_ID" \
  --subnet-mode=custom
gcloud compute networks subnets create "$SUBNET" --project="$PROJECT_ID" \
  --network="$NETWORK" --region="$REGION" --range=10.10.0.0/20 \
  --enable-private-ip-google-access

# Check whether a Cloud Router / NAT already exists in this region:
gcloud compute routers list --project="$PROJECT_ID" --filter="region:$REGION"
```

Keep Cloud NAT off for preview and production deployments (Section 1). Only if
you intentionally opt out of the no-internet guardrail (for runtime `pip` /
`apt-get` or public image pulls), attach a Cloud NAT gateway to `$SUBNET` via
`gcloud compute routers create` and
`gcloud compute routers nats create --nat-custom-subnet-ip-ranges="$SUBNET"`.

**Buckets:**

```bash
gcloud storage buckets create "gs://$IN_BUCKET" "gs://$OUT_BUCKET" \
  --project="$PROJECT_ID" --location="$REGION" --uniform-bucket-level-access
```

**Service accounts and IAM:**

```bash
gcloud iam service-accounts create hpc-job --project="$PROJECT_ID" \
  --display-name="HPC Batch job VMs"
gcloud iam service-accounts create hpc-mcp --project="$PROJECT_ID" \
  --display-name="HPC Batch MCP server"

# Job service account (hpc-job):
for ROLE in roles/batch.agentReporter roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$JOB_SA" --role="$ROLE"
done
gcloud storage buckets add-iam-policy-binding "gs://$IN_BUCKET" \
  --member="serviceAccount:$JOB_SA" --role=roles/storage.objectViewer
gcloud storage buckets add-iam-policy-binding "gs://$OUT_BUCKET" \
  --member="serviceAccount:$JOB_SA" --role=roles/storage.objectUser

# Runtime service account (hpc-mcp):
for ROLE in roles/batch.jobsEditor roles/logging.viewer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$RUN_SA" --role="$ROLE"
done
# Grant Service Account User on the job service account only, not the project.
gcloud iam service-accounts add-iam-policy-binding "$JOB_SA" \
  --project="$PROJECT_ID" \
  --member="serviceAccount:$RUN_SA" --role=roles/iam.serviceAccountUser
for B in "$IN_BUCKET" "$OUT_BUCKET"; do
  gcloud storage buckets add-iam-policy-binding "gs://$B" \
    --member="serviceAccount:$RUN_SA" --role=roles/storage.objectViewer
done
```

If jobs pull images from a private Artifact Registry repository, also grant
`roles/artifactregistry.reader` on that repository to `$JOB_SA`.

-   **Trust boundary:** all Batch job VMs share `$JOB_SA`, which has
    `roles/storage.objectUser` on all of `gs://$OUT_BUCKET`. Per-user output
    prefixes anchored at
    `<allowed_output_prefix><user_hash>/<subpath>/<job_id>/` and split
    `ALLOWED_INPUT_BUCKETS` / `ALLOWED_OUTPUT_BUCKETS` are MCP control-plane
    guardrails, not VM-to-VM tenant isolation against arbitrary job code (see
    the [README](../README.md#architecture)). Scope each deployment to a
    mutually trusted cohort, and provision a separate GCP project, buckets, and
    `JOB_SERVICE_ACCOUNT` for every mutually untrusted team. Because
    `ALLOW_SCRIPTS=true` and container jobs with shell entrypoints (passing
    caller-supplied `command` arrays such as `["/bin/bash", "-c", ...]` to
    `container.commands`) cannot fit arbitrary multi-line code in the 110-byte
    permission-card `Program` field and execute under the shared `$JOB_SA`,
    treat both as high-risk for untrusted-data workloads: set
    `ALLOWED_IMAGE_PREFIXES` with `ALLOW_SCRIPTS=false` and enforce locked-down,
    non-shell `ENTRYPOINT` images whenever processing untrusted inputs.
-   **Recommended — Cloud Storage connector (and optional direct user
    uploads):** end users do not need bucket IAM roles to run Batch jobs or read
    inline outputs via `read_output_text`. However, because the **Cloud Storage
    connector** recommended in Section 5 calls the Cloud Storage MCP server as
    the end user, grant `group:$HPC_GROUP` `roles/mcp.toolUser` on `$PROJECT_ID`
    and `roles/storage.objectViewer` on `gs://$IN_BUCKET` for read-only input
    inspection (or `roles/storage.objectUser` on `gs://$IN_BUCKET` only if users
    also upload inputs directly, noting that bucket-level `objectUser` lets any
    group member overwrite or delete other members' input objects) and
    optionally `roles/storage.objectViewer` on `gs://$OUT_BUCKET` (noting that
    bucket-level viewer access lets any group member read other members'
    outputs):

    ```bash
    gcloud projects add-iam-policy-binding "$PROJECT_ID" \
      --member="group:$HPC_GROUP" --role=roles/mcp.toolUser
    gcloud storage buckets add-iam-policy-binding "gs://$IN_BUCKET" \
      --member="group:$HPC_GROUP" --role=roles/storage.objectViewer
    ```

    Because `roles/mcp.toolUser` at project scope covers all enabled Google
    Cloud MCP APIs in `$PROJECT_ID` (and the Cloud Storage connector requests
    the `devstorage.read_write` OAuth scope, making Section 5's mutating-tool
    **Block** policy important whenever users hold write IAM on any bucket), you
    can optionally scope `roles/mcp.toolUser` with an IAM Condition
    (`--condition='expression=resource.service == "storage.googleapis.com",title=storage-mcp-only'`).

    Because the skill's regulated-data safeguard is cooperative rather than
    enforced out of band, **omitting end-user read IAM
    (`roles/storage.objectViewer` and `roles/storage.objectUser`) on regulated
    buckets is the primary out-of-band control.** Setting `read_object` to
    **Block** in Section 5 is only a secondary defense-in-depth layer (and
    **Ask** can be bypassed by sticky always-allow): even with `read_object`
    blocked, `list_objects` and `get_object_metadata` still expose object names
    and custom GCS `metadata` key/value pairs, users keep direct GCS read IAM
    outside Gemini Enterprise, Gemini Enterprise (Classic) lacks the per-tool
    **Block** table, and any unconfigured tools exposed under a non-**Block**
    default (such as `read_text`, `list_buckets`, or `get_bucket_metadata`)
    would remain callable. For strict out-of-band isolation of regulated inputs
    on the Batch path as well, pair omitted end-user bucket read IAM with
    locked-down non-shell `ENTRYPOINT` images above (`ALLOW_SCRIPTS=false` +
    `ALLOWED_IMAGE_PREFIXES`) vetted to emit only aggregate outputs and
    non-sensitive logs (or also set `get_job_logs` to **Block**); restricting
    `read_output_text` and `get_job_logs` alone while allowing arbitrary scripts
    still leaves `list_job_outputs` object names (and `read_object` if
    `$OUT_BUCKET` grants end-user viewer IAM). If you enforce a VPC-SC perimeter
    in Section 7, also add an identity-scoped VPC-SC ingress rule for those
    users (see Section 7).

**Confirmation key (Secret Manager)** — signs 15-minute HMAC confirmation tokens
shared across all Cloud Run instances:

```bash
python3 -c 'import secrets; print(secrets.token_hex(32), end="")' | \
  gcloud secrets create hpc-mcp-confirmation-key --data-file=- \
  --project="$PROJECT_ID"
gcloud secrets add-iam-policy-binding hpc-mcp-confirmation-key \
  --project="$PROJECT_ID" \
  --member="serviceAccount:$RUN_SA" --role=roles/secretmanager.secretAccessor
```

**OAuth web client:**

1.  In the Google Cloud console for `PROJECT_ID`, open **Google Auth Platform**
    (**APIs & Services** → **OAuth consent screen**). Set the audience to
    **Internal** (so only accounts in your Workspace organization can obtain
    tokens) and add only `openid` and `.../auth/userinfo.email`.
2.  Create an OAuth client ID of type **Web application** with authorized
    redirect URI `https://vertexaisearch.cloud.google.com/oauth-redirect`.
3.  Keep the client secret for Section 5 only, and export the client ID before
    Section 4:

```bash
export CLIENT_ID="<your-client-id>"
```

## 3. Workspace checklist

Skip this section if you allow access with `ALLOWED_USERS` or `ALLOWED_DOMAINS`
instead of `ALLOWED_GROUPS`.

| Setting | Action |
| --- | --- |
| **Groups Reader role** | In `admin.google.com` → **Account** → **Admin roles** → **Groups Reader** → **Assign admin** → **Assign service accounts**, assign `hpc-mcp@PROJECT_ID.iam.gserviceaccount.com`. (Alternative for a flat, non-nested group whose members can view membership *and* that holds no GCP IAM bindings or privileges `hpc-mcp` should not inherit — such as Section 2's `roles/mcp.toolUser` or `gs://$IN_BUCKET` `objectUser` bindings: add `hpc-mcp` directly as a member of `HPC_GROUP`.) |

Use a dedicated, closed security group for `HPC_GROUP` so nested subgroups
cannot hold non-member roles (`BLOCKED`, `APPLICANT`, `INVITEE`, `REJECTED`) on
the allowlisted group. Groups Reader is read-only across groups in your
organization.

## 4. Deploy the server

From the solution directory (`solutions/csw_batch_mcp/`, which contains the
`csw_batch_mcp/` package and the `Dockerfile`), deploy Cloud Run from source. In
organizations that disable automatic default service account grants, ensure the
Cloud Build service account holds `roles/run.builder`.

```bash
gcloud run deploy hpc-mcp --source=. --project="$PROJECT_ID" --region="$REGION" \
  --service-account="$RUN_SA" \
  --ingress=all --no-invoker-iam-check \
  --max-instances=10 --concurrency=20 --timeout=120 \
  --set-secrets=CONFIRMATION_KEY=hpc-mcp-confirmation-key:latest \
  --set-env-vars="^|^CONFIRMATION_MODE=platform\
|ALLOWED_CLIENT_IDS=$CLIENT_ID\
|ALLOWED_GROUPS=$HPC_GROUP\
|BATCH_PROJECT=$PROJECT_ID\
|BATCH_REGION=$REGION\
|JOB_SERVICE_ACCOUNT=$JOB_SA\
|ALLOWED_BUCKETS=gs://$IN_BUCKET/,gs://$OUT_BUCKET/\
|ALLOWED_INPUT_BUCKETS=gs://$IN_BUCKET/\
|ALLOWED_OUTPUT_BUCKETS=gs://$OUT_BUCKET/\
|BATCH_NETWORK=projects/$PROJECT_ID/global/networks/$NETWORK\
|BATCH_SUBNETWORK=projects/$PROJECT_ID/regions/$REGION/subnetworks/$SUBNET"
```

Gemini Enterprise sends the user's OAuth bearer token rather than a Cloud Run
invoker identity, so `--no-invoker-iam-check` lets the server authenticate and
authorize every `POST /mcp` request itself. Use `--ingress=all` for initial
bring-up and verification, then harden production deployments behind an external
Application Load Balancer with Cloud Armor and
`--ingress=internal-and-cloud-load-balancing` (Section 7). Note the deployed
service URL; the connector URL is `<service URL>/mcp`.

**Warning:** `CONFIRMATION_MODE=platform` (recommended; 8 tools, 1 submit
permission card) requires Section 5's **Ask** policy on `submit_batch_job` and
`cancel_batch_job` before opening access to end users. Until Section 5's
per-tool policies are saved, keep **Manage access** restricted to your admin
test account. If you instead omit `CONFIRMATION_MODE=platform` during initial
setup (default `chat` mode: 7 tools, cooperative in-chat `"yes"` confirmation),
after redeploying with `CONFIRMATION_MODE=platform` return to Section 5 to click
**Refresh tools** again and set `preview_batch_job` to **Allow** before widening
end-user access.

### Environment variables

| Variable | Value | Notes |
| --- | --- | --- |
| `CONFIRMATION_MODE` | `platform` | Recommended (8 tools, 1 submit card with 8 job/cost fields). Requires `REQUIRE_CONFIRMATION=true` (default) and Section 5's **Ask** policy before opening end-user access. |
| `ALLOWED_CLIENT_IDS` | `CLIENT_ID` | Required. OAuth web client ID from Section 2; tokens from other clients receive HTTP 401. |
| `ALLOWED_GROUPS` | `HPC_GROUP` | Comma-separated groups. Leave `ALLOWED_DOMAINS` and `ALLOWED_USERS` unset to admit only group members. |
| `ALLOWED_USERS`, `ALLOWED_DOMAINS` | Optional | Comma-separated emails or Workspace domains (checked via OIDC `userinfo` `hd`). At least one of `ALLOWED_USERS`, `ALLOWED_DOMAINS`, or `ALLOWED_GROUPS` is required. |
| `BATCH_PROJECT` | `PROJECT_ID` | Required. Google Cloud project where Cloud Batch jobs run. |
| `BATCH_REGION` | `REGION` | Cloud Batch region (default `us-central1`). |
| `JOB_SERVICE_ACCOUNT` | `hpc-job@...` | Required. Service account email attached to Batch job VMs. |
| `ALLOWED_BUCKETS` | `gs://IN_BUCKET/,gs://OUT_BUCKET/` | Required (`gs://bucket/prefix/` also works). |
| `ALLOWED_INPUT_BUCKETS`, `ALLOWED_OUTPUT_BUCKETS` | `gs://IN_BUCKET/`, `gs://OUT_BUCKET/` | Required for multi-user deployments (each defaults to `ALLOWED_BUCKETS`). The server logs a startup warning if input and output locations overlap or are unsplit. Setting both prevents MCP callers from mounting another user's outputs as `$INPUT_DIR` or targeting `$IN_BUCKET` as `output_uri` (control-plane guardrail; see Section 2's trust-boundary note). Jobs write under `<allowed_output_prefix><user_hash>/<subpath>/<job_id>/` (anchoring `<user_hash>/` as the first segment under the matched allowed output prefix), and callers may still pass their own earlier outputs as `input_uri` for multi-stage pipelines. |
| `BATCH_NETWORK`, `BATCH_SUBNETWORK` | Full VPC and subnet resource names | Required while `ALLOW_EXTERNAL_IP` is `false` (default). Keep `ALLOW_EXTERNAL_IP=false` and Cloud NAT off so job VMs have no public internet access. If you instead use the default network with external IPs, replace `BATCH_NETWORK` and `BATCH_SUBNETWORK` with `ALLOW_EXTERNAL_IP=true` in the deploy command above. |
| `CONFIRMATION_KEY` | Secret Manager (`latest`) | Shared HMAC key across all Cloud Run instances (at least 16 printable bytes; 32 random bytes hex-encoded recommended). |
| `MACHINE_TYPES` | Optional | Default `e2-standard-2,4,8` and `n2-standard-2,4,8`; first is default. Allowed families are `e2`, `n2`, `n2d`, `c2d`, `c3`, `c3d`, and `n4` (`-standard-<vCPUs>`). With `CONFIRMATION_MODE=platform`, every configured type must have a built-in list price (`e2`, `n2`, `n2d`, `c2d` only), or the server refuses to start. |
| `ALLOWED_IMAGE_PREFIXES` | Optional | Example: `REGION-docker.pkg.dev/PROJECT_ID/`. Restricts `container_image` references and defaults `ALLOW_SCRIPTS=false` (disabling host `script` jobs) unless you explicitly set `ALLOW_SCRIPTS=true`. Because the permission card truncates `Program` at 110 bytes and container jobs pass caller-supplied `command` arrays under the shared `$JOB_SA`, use `ALLOWED_IMAGE_PREFIXES` with `ALLOW_SCRIPTS=false` and locked-down, non-shell `ENTRYPOINT` images for untrusted-data workloads (see Section 2's trust-boundary note). |
| `ALLOW_SCRIPTS` | Optional | Defaults to `true` when `ALLOWED_IMAGE_PREFIXES` is empty, and `false` when `ALLOWED_IMAGE_PREFIXES` is set. High-risk on untrusted-data workloads because full multi-line scripts exceed the 110-byte `Program` card preview (see Section 2). |
| `REQUIRE_CONFIRMATION`, `READ_ONLY_TOOLS` | Optional | `REQUIRE_CONFIRMATION` defaults to `true` (required in `platform` mode). Setting `READ_ONLY_TOOLS=true` hides job-submission and cancellation tools (`preview_batch_job`, `submit_batch_job`, `cancel_batch_job`). |
| `MAX_TASKS`, `MAX_PARALLELISM`, `MAX_RUN_SECONDS` | Optional | Defaults `64`, `16`, `3600`. |
| `GPU_MACHINE_TYPES` | Optional (empty = off) | Comma-separated opt-in GPU shapes: `g2-standard-4/8/12/16/24/32/48/96` (NVIDIA L4) and `a2-highgpu-1g/2g/4g/8g` (NVIDIA A100 40GB). Requires both `ALLOWED_IMAGE_PREFIXES` and `GPU_VM_IMAGE`. GPU jobs run on-demand (`STANDARD`) VMs only and reject `spot=true`. |
| `GPU_VM_IMAGE` | Required when `GPU_MACHINE_TYPES` is set | `cos` (no-NAT Container-Optimized OS; Batch runs GPU containers with `--privileged` and overrides `ENTRYPOINT`) or `batch-debian` (non-privileged Batch Debian; requires internet egress or Cloud NAT for driver install). |
| `MAX_GPU_TASKS`, `MAX_GPU_PARALLELISM` | Optional | Defaults `4`, `2` (enforced on top of `MAX_TASKS` and `MAX_PARALLELISM`). |
| `MAX_GPU_COST_USD` | Optional | Per-job VM-time cost ceiling cap in USD for GPU jobs (excludes boot/driver/image-pull overhead and disks). Unset by default. |

### Optional: Enabling GPU jobs

GPU jobs are **off by default** (`GPU_MACHINE_TYPES` empty). To enable on-demand
GPU Cloud Batch jobs:

-   **Supported shapes and regions:** Set `GPU_MACHINE_TYPES` to a
    comma-separated subset of `g2-standard-*` (`4, 8, 12, 16, 24, 32, 48, 96` —
    1 to 8 NVIDIA L4 GPUs) and `a2-highgpu-*` (`1g, 2g, 4g, 8g` — 1 to 8 NVIDIA
    A100 40GB GPUs). Spot GPUs, reservations, TPUs, H100 (`a3-*`), T4/V100
    (`n1-standard-*`), and multi-node MPI GPU clusters are out of scope in v1.
    The server restricts GPU allocation to `BATCH_REGION`
    (`allowedLocations: ["regions/$REGION"]`), so verify that your chosen GPU
    family is available in `$REGION` before enabling it.
-   **Request GPU quota:** New projects often start with `0` GPU quota. Check
    your project's regional quotas (`NVIDIA_L4_GPUS`, `NVIDIA_A100_GPUS`, and
    `A2_CPUS` — `a2-highgpu-*` enforces a dedicated regional `A2_CPUS` quota
    that defaults to `0` on new projects and `12` on standard projects) as well
    as the global `GPUS_ALL_REGIONS` quota, and request increases in **IAM &
    Admin** → **Quotas & System Limits** if needed:

    ```bash
    gcloud compute regions describe "$REGION" --project="$PROJECT_ID" \
      --flatten=quotas \
      --format="table(quotas.metric,quotas.usage,quotas.limit)" \
      | grep -E "METRIC|NVIDIA_L4_GPUS|NVIDIA_A100_GPUS|A2_CPUS"
    gcloud compute project-info describe --project="$PROJECT_ID" \
      --flatten=quotas \
      --format="table(quotas.metric,quotas.usage,quotas.limit)" \
      | grep -E "METRIC|GPUS_ALL_REGIONS"
    ```

-   **CUDA images and `ALLOWED_IMAGE_PREFIXES`:** The server refuses to start
    with `GPU_MACHINE_TYPES` set unless `ALLOWED_IMAGE_PREFIXES` is also
    configured, because GPU jobs require container images (`script` jobs are
    always rejected on GPU shapes). Mirror or build vetted CUDA images in your
    project's Artifact Registry (`$REGION-docker.pkg.dev/$PROJECT_ID/<repo>/`,
    granting `roles/artifactregistry.reader` to `$JOB_SA`). For trusted cohorts
    without VPC-SC, you can optionally append
    `,us-docker.pkg.dev/deeplearning-platform-release/gcr.io/` to allow Google
    Deep Learning Containers directly (note this admits all public DLC tags on
    both CPU and GPU jobs, so mirroring specific digest-pinned images into your
    own Artifact Registry is recommended). Setting `ALLOWED_IMAGE_PREFIXES`
    defaults `ALLOW_SCRIPTS=false` (set `ALLOW_SCRIPTS=true` explicitly only if
    you want host scripts on CPU jobs alongside GPU containers).
-   **Choose `GPU_VM_IMAGE` (`cos` vs `batch-debian`):** The server requires
    `GPU_VM_IMAGE` to be set explicitly whenever `GPU_MACHINE_TYPES` is set:
    -   `GPU_VM_IMAGE=cos`: runs GPU jobs on Container-Optimized OS, which works
        without Cloud NAT (`ALLOW_EXTERNAL_IP=false`) via Private Google Access.
        Cloud Batch Agent runs COS GPU containers with `--privileged` to expose
        NVIDIA devices and overrides `ENTRYPOINT` with a `/bin/sh` wrapper
        script (so callers must pass a non-empty executable `command` such as
        `["/bin/bash", "-c", ...]`).
    -   `GPU_VM_IMAGE=batch-debian`: runs non-privileged containers on Batch
        Debian and preserves locked-down image `ENTRYPOINT`s (can be used with
        `ALLOW_EXTERNAL_IP=false` when your VPC has Cloud NAT, or with
        `ALLOW_EXTERNAL_IP=true`). Requires internet egress for NVIDIA driver
        installation on VM boot.
-   **Cost and caps:** GPU jobs run on-demand (`STANDARD`) VMs only (rejecting
    `spot=true`) and automatically configure `installGpuDrivers`,
    `accelerators`, a boot disk of `max(100 GB, boot_disk_gb)` (up to 2,000 GB),
    and `--shm-size` (8 GB on `g2-standard-4`, 16 GB on larger shapes; Batch
    Agent attaches GPUs automatically without `--gpus all`). Set
    `MAX_GPU_TASKS` (default `4`), `MAX_GPU_PARALLELISM` (default `2`),
    `MAX_RUN_SECONDS`, and `MAX_GPU_COST_USD` (for example
    `MAX_GPU_COST_USD=25`) to bound spend. Built-in on-demand `us-central1` list
    prices (as of 2026-10) are scaled outside `us-central1` by `1.25x` (`1.3x`
    in `asia-northeast1`/`3`, `1.4x` in `europe-west6`, `1.65x` in
    `me-central2`); note that `MaxCost` and `MAX_GPU_COST_USD` cover VM run time
    only and exclude driver/image setup time (~5–6 min) and boot disk charges.
    Platform permission cards show the GPU model/count and boot disk size inside
    the existing `Machine` row (for example
    `g2-standard-24 + 2x NVIDIA L4, 100GB disk, standard VMs`).
-   **Deployment-wide trust boundary and VPC-SC:** Section 1 and Section 2
    guardrails still apply — mutually trusted cohort per project, split
    input/output buckets, mandatory **Ask** policy on `submit_batch_job` and
    `cancel_batch_job`, and `ALLOW_EXTERNAL_IP=false` with no Cloud NAT.
    Enabling `GPU_MACHINE_TYPES` (especially with `GPU_VM_IMAGE=cos`, where
    containers run `--privileged` and override `ENTRYPOINT`) widens the trust
    boundary of the **entire deployment**, not just GPU jobs, because CPU and
    GPU jobs share `$JOB_SA`, buckets, and `ALLOWED_IMAGE_PREFIXES`. Keep
    deployments holding untrusted or regulated data GPU-disabled, and isolate
    GPU workloads in a separate project, buckets, and `$JOB_SA`. Under VPC-SC
    (Section 7), mirror your vetted CUDA image into your project's Artifact
    Registry and verify a dry-run GPU job under your perimeter, since
    `installGpuDrivers: true` also fetches COS NVIDIA driver artifacts at VM
    boot.

To enable GPUs in Section 4's `gcloud run deploy`, add a trailing `\` to the
`BATCH_SUBNETWORK` line and append these variables before the closing `"` of
`--set-env-vars` (replace `<repo>` with your Artifact Registry repository, or
append `,us-docker.pkg.dev/deeplearning-platform-release/gcr.io/` for trusted
non-VPC-SC cohorts):

```text
|ALLOWED_IMAGE_PREFIXES=$REGION-docker.pkg.dev/$PROJECT_ID/<repo>/\
|GPU_MACHINE_TYPES=g2-standard-4,g2-standard-24\
|GPU_VM_IMAGE=cos\
|MAX_GPU_TASKS=4\
|MAX_GPU_PARALLELISM=2\
|MAX_GPU_COST_USD=25
```

After updating Cloud Run with `GPU_MACHINE_TYPES`, return to Section 5 and click
**Refresh tools** so Gemini Enterprise picks up the updated `submit_batch_job`
and `preview_batch_job` schemas.

### Startup and health check

The server refuses to start if any required variable is missing or malformed.
Check Cloud Run startup logs for the active allowlist line, for example:

```text
allowlist configured: 0 user(s), 0 domain(s), 1 group(s)
```

Verify the server responds on `GET /` (do **not** probe `/healthz` — Cloud Run's
front end intercepts `/*z` paths on `*.run.app` and returns an HTML 404). Once
fronted by an external Application Load Balancer with
`--ingress=internal-and-cloud-load-balancing` (Section 7), use the load
balancer's HTTPS base URL here and in Section 5:

```bash
curl -fsS "<service URL>/"
# Expect HTTP 200 JSON: {"server": {"name": "hpc-mcp", ...}}
```

## 5. Gemini Admin Console checklist

Configure the connector in `gemini.admin.google.com` → **Library** →
**Connectors**:

| Setting | Action |
| --- | --- |
| **Custom MCP connector** | Click **Add MCP server** → **OAuth 2.0**. Enter Server URL `<service URL>/mcp`, Authorization URL `https://accounts.google.com/o/oauth2/v2/auth`, Authorization URL Parameters `&access_type=offline&prompt=consent`, Token URL `https://oauth2.googleapis.com/token`, Client ID and secret (Section 2), and Scopes `openid email`. Click **Verify** and **Create**. Open **Manage access**, turn it **On** (scoped to your admin test account until per-tool policies are saved if deploying in `platform` mode), and click **Save** (**Default = Allow** alone does not make the connector available). Authorize once with an admin account in `HPC_GROUP` (an admin outside the allowlist gets HTTP 403), then click **Refresh tools** to publish the 8 tools (7 in `chat` mode). |
| **Agent skill (`hpc-batch-mcp`)** | Build `hpc-batch-mcp.zip` from `solutions/csw_batch_mcp/skills/hpc_batch_mcp/` (`SKILL.md` at zip root, well under the 500 KiB limit) and upload it on the connector's **Skills** tab. |
| **Per-tool policy** | Set **Default** to **Ask**; set read tools (`get_batch_job`, `list_batch_jobs`, `get_job_logs`, `list_job_outputs`, `read_output_text`, `preview_batch_job`) to **Allow**; set `submit_batch_job` and `cancel_batch_job` to **Ask**. Gemini Enterprise enforces **Ask** outside the model, even in Auto mode. Once saved, widen **Manage access** to your target HPC users. |
| **Cloud Storage connector (recommended)** | Enable the **Cloud Storage** connector alongside the Batch MCP connector for HPC users with read tools allowed and all other tools fail-closed: set **Default** (access for new tools) to **Block**, set `list_objects`, `get_object_metadata`, and `read_object` to **Allow**, and keep mutating tools (`write_text`, `delete_object`, `create_bucket`, `delete_bucket`) **Block** (or **Ask** if write access is needed). Without it, inspecting bucket contents or reading small input files (`<= 8 MiB`) requires launching a Cloud Batch job, adding VM startup latency to every read. Requires end-user IAM (`roles/mcp.toolUser` on `$PROJECT_ID` and `roles/storage.objectViewer` on `gs://$IN_BUCKET`, Section 2) and, under VPC-SC or `enforcedProjects`, both an identity-scoped ingress rule (Section 7) and `google_cloud_storage` in `discoveryengine.managed.allowedDataSources`. Note that the Cloud Storage connector uses the `global` MCP endpoint without regional Data Residency commitments. For regulated-data buckets, follow Section 2 (omitting end-user bucket read IAM is the primary out-of-band control). |
| **Google Cloud CLI connector** | Turn it **Off** for HPC users so Batch work runs through this server instead of `gcloud`. |

Build the connector skill zip from `solutions/csw_batch_mcp/` in a subshell (so
your working directory stays in `solutions/csw_batch_mcp/` and the zip is
written outside the source tree):

```bash
(cd skills/hpc_batch_mcp && zip -r /tmp/hpc-batch-mcp.zip SKILL.md references)
```

Upload `/tmp/hpc-batch-mcp.zip` on the connector's **Skills** tab. The skill
teaches the agent the 1-task pilot workflow, confirmation card rules,
output-path handling, Cloud Storage connector input reads, regulated-data
safeguards, and no-internet container image rules for this server.

If connector creation fails with no error message, check whether your Gemini
Enterprise tenant's organization enforces
`constraints/discoveryengine.managed.disableCustomMcpServerConnector` (or pass
`--project="$PROJECT_ID" --effective` for a project-scoped check), or contact
your Google account team:

```bash
gcloud org-policies describe \
  discoveryengine.managed.disableCustomMcpServerConnector \
  --organization="<ORG_ID>" --effective
```

**Gemini Enterprise (Classic) only** (a Gemini Enterprise app in your own Google
Cloud project): configure the Custom MCP connector in the Google Cloud console
(**Gemini Enterprise** → **Data stores / Connectors** → **Custom MCP**) using
the same OAuth fields above, authorize with an allowlisted account
(`HPC_GROUP`), click **Reload custom actions**, enable the tools, enable the
Cloud Storage connector (read tools only) alongside it if available, and turn
off the Google Cloud CLI connector in the app's connector settings. Note two
Classic-specific requirements:

-   When VPC-SC or egress enforcement is active on the Classic data store,
    configure `allowedEgressFqdns` (your MCP server host, `accounts.google.com`,
    and `oauth2.googleapis.com`) and `allowedDataSources` (`custom_mcp`, plus
    `google_cloud_storage` if enabling the Cloud Storage connector).
-   Because Gemini Enterprise (Classic) relies on MCP tool annotations rather
    than the `gemini.admin.google.com` per-tool Ask table, admins using
    `CONFIRMATION_MODE=platform` should verify that confirmation cards trigger
    on `submit_batch_job` and `cancel_batch_job` before widening access to end
    users.

## 6. Verify

### Test from Gemini Enterprise

Have a user in `HPC_GROUP` open the connector list in Gemini Enterprise, click
**Connect** on the Batch MCP connector, accept the email-only consent prompt
(`openid email`), and run this sample prompt (with only the Batch MCP connector
enabled in this test chat so the `read_output_text` check is deterministic):

```text
Run a 1-task Cloud Batch job on e2-standard-2 Spot, max 5 minutes, that writes "hello" to ok.txt in gs://OUT_BUCKET/verify/. Then read ok.txt back.
```

Expect:

1.  No permission card on `preview_batch_job` (the agent calls it first to
    validate the job, compute the cost ceiling, and obtain a confirmation
    token).
2.  A visible chat summary followed by a single permission card for
    `submit_batch_job` showing the 8 job and cost rows (`Estimate`, `Input`,
    `Machine`, `MaxCost`, `Output`, `Program`, `Tasks`, `TimeLimit`, with
    `MaxCost` under `$0.01`). Approve it. (If `CONFIRMATION_MODE` was left at
    the `chat` default instead of `platform`, expect two permission cards plus a
    chat confirmation when Section 5's Ask policy is on.)
3.  No permission card on `get_batch_job`, `list_job_outputs`, or
    `read_output_text`, and `hello` in the final reply.

### Server logs and job attribution

In Cloud Run (**`hpc-mcp`** → **Logs**), the server emits single-line JSON log
entries (`{"severity": ..., "message": ...}`) where `user_hash` matches the
trailing 12-character hash on the Batch job's `labels.requested-by`. On the
first request in each 5-minute cache window, `message` contains entries such as
(reading `(direct)` instead of `(transitive)` on non-premium Cloud Identity
SKUs):

```text
group check (transitive): group=$HPC_GROUP user_hash=<12-char hash> member=True
auth ok: user_hash=<12-char hash> azp=$CLIENT_ID
```

Inspect the submitted job's labels, network, and service account:

```bash
gcloud batch jobs describe JOB_ID --project="$PROJECT_ID" --location="$REGION" \
  --format="yaml(labels,allocationPolicy.network,allocationPolicy.serviceAccount)"
# labels.created-via: hpc-mcp
# labels.requested-by: user_example_com-<12-char hash>
# noExternalIpAddress: true
# serviceAccount.email: hpc-job@PROJECT_ID.iam.gserviceaccount.com
```

Because the server calls Cloud Batch as the runtime service account
(`hpc-mcp@...`), Cloud Batch Data Access audit logs record the runtime service
account rather than the end user. Use `labels.requested-by` on each Batch job
and correlate its trailing 12-character `user_hash` with Cloud Run's request
logs to attribute jobs to callers.

### Deny path, revocation, and optional smoke test

-   **Deny path:** Have a user outside `HPC_GROUP` connect and send any request
    to the connector. They can complete OAuth sign-in, but every `POST /mcp`
    request (including `initialize` and `tools/list`) returns HTTP 403 (`your
    account is not allowed to use this server`), and Cloud Run logs show
    `member=False` and `auth denied`.
-   **Access revocation:** Remove a user from `HPC_GROUP`. Combined with the
    server's 5-minute token and group caches, revocation takes effect within
    about 10 minutes.
-   **Scripted smoke test (optional, dedicated test deployment only):**
    `tools/smoke_test.py` exercises `GET /`, HTTP 401 refusal (and HTTP 403
    refusal when `--denied-token-cmd` or `MCP_DENIED_BEARER_TOKEN` is passed),
    MCP handshake, job submit/poll/logs/outputs, and cancel end to end. Each run
    submits two short billed jobs (Spot CPU jobs by default, or on-demand GPU
    jobs with `--gpu`) and leaves `ok.txt` (plus `gpu.txt` under `--gpu`) under
    the output path for you to clean up afterward (pass `--container-image` if
    `ALLOW_SCRIPTS=false` or `--gpu` is set). Run it only against a dedicated
    test deployment whose allowlist includes your token's user and whose
    `ALLOWED_CLIENT_IDS` includes your test token's `azp` — never widen
    `ALLOWED_CLIENT_IDS` on a production deployment just to run smoke tests:

```bash
python3 tools/smoke_test.py \
  --url "<test service URL>" \
  --output-uri "gs://$OUT_BUCKET/verify/" \
  --mode platform \
  --token-cmd "gcloud auth print-access-token"

# Optional GPU smoke test (when GPU_MACHINE_TYPES is configured; defaults to
# g2-standard-4 and a 900s timeout; override with --machine-type as needed):
python3 tools/smoke_test.py \
  --url "<test service URL>" \
  --output-uri "gs://$OUT_BUCKET/verify-gpu/" \
  --mode platform \
  --gpu \
  --container-image "<allowlisted CUDA image>" \
  --token-cmd "gcloud auth print-access-token"
```

## 7. Hardening (recommended, after verify)

### VPC Service Controls perimeter (recommended, not required)

Put `PROJECT_ID` in a VPC Service Controls (VPC-SC) perimeter so a job cannot
use Private Google Access to read or write buckets in other projects:

-   **Restrict:** `storage.googleapis.com`, `batch.googleapis.com`,
    `logging.googleapis.com`, `artifactregistry.googleapis.com`,
    `secretmanager.googleapis.com`.
-   **Keep `run.googleapis.com` unrestricted** so Gemini Enterprise can reach
    the Cloud Run server from outside your perimeter.
-   **Outbound server auth calls:** `cloudidentity.googleapis.com`,
    `oauth2.googleapis.com`, and `openidconnect.googleapis.com` (used when
    `ALLOWED_DOMAINS` is set) are not VPC-SC restricted services; do not route
    Cloud Run egress exclusively to `restricted.googleapis.com`.
-   **Ingress rule for `hpc-mcp@`:** Cloud Run runs outside the perimeter's VPC
    network, so without this rule its Batch, Storage, and Logging calls, and
    Cloud Run's secret fetch at startup, are denied. Because `ingress.yaml`
    below uses `accessLevel: '*'` for `hpc-mcp@`, keep `hpc-mcp@` keyless
    (`constraints/iam.disableServiceAccountKeyCreation`) and avoid granting
    `roles/iam.serviceAccountTokenCreator` on it.
-   **Egress rule for `mirror.gcr.io`** (only if jobs pull cached Docker Hub
    images from `mirror.gcr.io`; images in your project's Artifact Registry need
    no egress rule): allow `artifactregistry.googleapis.com/DockerRead` to
    `projects/342927644502` (`ANY_IDENTITY`, Google's public Docker Hub cache
    project documented in [Artifact Registry VPC-SC
    docs](https://cloud.google.com/artifact-registry/docs/securing-with-vpc-sc)).
-   **Restrict job VPC egress to restricted APIs (defense in depth):** Because
    this perimeter restricts only 5 services (leaving `run.googleapis.com` and
    other Google APIs unrestricted), compromised job VMs on `$NETWORK` could
    otherwise exfiltrate bucket data over Private Google Access to unrestricted
    Google APIs or external `*.run.app` endpoints. To close that path without
    affecting Cloud Run's outbound auth calls, configure DNS/routing on the job
    VPC `$NETWORK` to `restricted.googleapis.com` (`199.36.153.4/30`) and enable
    `--perimeter-enable-vpc-accessible-services` with
    `--perimeter-vpc-allowed-services=RESTRICTED-SERVICES` on the perimeter.
-   **Validate in dry-run first:** this perimeter configuration was validated
    end to end in VPC-SC dry-run mode, not enforced mode. Admins need their own
    ingress rule or access level. For the Cloud Storage connector recommended in
    Section 5 (`list_objects`, `get_object_metadata`, `read_object`, with
    Section 2 IAM), note that Gemini Enterprise calls Cloud Storage from
    Google-managed backend IPs rather than corporate workstation IPs, so an
    IP-based access level will not cover it — add an identity-scoped ingress
    rule for `group:$HPC_GROUP` (or its members) scoped to read-only operations
    (or `roles/storage.objectViewer`) on `storage.googleapis.com` for
    `projects/$PROJECT_NUMBER`, paired with an MCP-aware custom access level
    (`api.mcp.is_mcp == true && api.mcp.tool.is_read_only == true`). If you use
    `accessLevel: "*"` without an `api.mcp.*` condition instead, note the
    residual risk: that rule also opens non-MCP `gcloud storage`, REST/gRPC, and
    Console access to `storage.googleapis.com` on `projects/$PROJECT_NUMBER`
    from any IP on the internet for `group:$HPC_GROUP`.

Example `ingress.yaml` (replace `PROJECT_ID` and `PROJECT_NUMBER`):

```yaml
- ingressFrom:
    identities:
    - serviceAccount:hpc-mcp@PROJECT_ID.iam.gserviceaccount.com
    sources:
    - accessLevel: '*'
  ingressTo:
    operations:
    - serviceName: batch.googleapis.com
      methodSelectors: [{method: '*'}]
    - serviceName: storage.googleapis.com
      methodSelectors: [{method: '*'}]
    - serviceName: logging.googleapis.com
      methodSelectors: [{method: '*'}]
    - serviceName: secretmanager.googleapis.com
      methodSelectors: [{method: '*'}]
    resources:
    - projects/PROJECT_NUMBER
```

Example `egress.yaml` (only needed if jobs pull Docker Hub images from
`mirror.gcr.io`; an uncached Docker Hub pull through an Artifact Registry remote
repository was not tested):

```yaml
- egressFrom:
    identityType: ANY_IDENTITY
  egressTo:
    operations:
    - serviceName: artifactregistry.googleapis.com
      methodSelectors:
      - method: artifactregistry.googleapis.com/DockerRead
    resources:
    - projects/342927644502
```

Create the perimeter in dry-run mode first (perimeter IDs use letters, digits,
and underscores only; omit `--perimeter-egress-policies=egress.yaml` if jobs do
not pull from `mirror.gcr.io`):

```bash
export POLICY_ID="<your-access-policy-id>"
gcloud access-context-manager perimeters dry-run create hpc_mcp \
  --policy="$POLICY_ID" \
  --perimeter-title="HPC Batch MCP" \
  --perimeter-type=regular \
  --perimeter-resources="projects/$PROJECT_NUMBER" \
  --perimeter-restricted-services=storage.googleapis.com,batch.googleapis.com,logging.googleapis.com,artifactregistry.googleapis.com,secretmanager.googleapis.com \
  --perimeter-ingress-policies=ingress.yaml \
  --perimeter-egress-policies=egress.yaml
```

After verifying a clean job run **and** a test `gcloud run deploy --source=.`
redeploy in dry-run mode with no unexpected `VpcServiceControlAuditMetadata`
audit entries, enforce the dry-run spec. Note that `--source=.` builds in Cloud
Build's default pool (outside the perimeter) and Cloud Run's service agent pulls
the resulting image from Artifact Registry; before enforcing, configure a Cloud
Build private pool or add ingress rules for your Cloud Build and Cloud Run
service accounts if redeploys are flagged in dry-run logs. When building in a
Cloud Build private pool inside the perimeter, also note that `Dockerfile` pulls
`gcr.io/distroless/python3-debian12:nonroot`, which is not in the VPC-SC exempt
read-only repository list — mirror that base image into your project's Artifact
Registry (and update `FROM` in `Dockerfile`) or add an egress rule for it:

```bash
gcloud access-context-manager perimeters dry-run enforce hpc_mcp \
  --policy="$POLICY_ID"
```

### Load balancer and Cloud Armor

For production deployments, put an external Application Load Balancer with Cloud
Armor in front of Cloud Run, switch Cloud Run ingress to
`--ingress=internal-and-cloud-load-balancing` (so direct `*.run.app` requests
cannot bypass the load balancer), and update the connector's Server URL (Section
5) and `GET /` health check (Section 4) to the load balancer's HTTPS domain.
Without Cloud Armor rate limiting, unauthenticated floods of bearer tokens can
trigger uncached HTTP 401 `tokeninfo` lookups up to
`max-instances * concurrency`, alongside unauthenticated `GET /` and
`DELETE /mcp` requests.

### Container images, Cloud NAT, and audit logs

-   **Keep Cloud NAT off unless needed:** Without Cloud NAT, `apt-get`,
    `pip install`, `conda`, Docker Hub, and GitHub downloads fail, preventing
    agent-written scripts from reaching the internet. Build tools into images in
    your project's Artifact Registry (`REGION-docker.pkg.dev/PROJECT_ID/...`),
    share the image references with users, and optionally enforce them with
    `ALLOWED_IMAGE_PREFIXES` (which also disables host `script` jobs by
    default). You can also pull cached public images from `mirror.gcr.io`,
    though it carries no cache-retention guarantee or vulnerability scanning and
    requires the VPC-SC egress rule above.
-   **Artifact Registry vulnerability scanning:** Turn on vulnerability scanning
    for your image repositories.
-   **Cloud Batch Data Access audit logs:** Enable **Data Read** and **Data
    Write** audit logs for **Batch API** (**IAM & Admin** → **Audit Logs**), and
    attribute jobs to callers via `labels.requested-by`.

## 8. Troubleshooting and support

| Error | Fix |
| --- | --- |
| `HTTP 403` ("not allowed to use this server") | Add the user to `HPC_GROUP` (or `ALLOWED_USERS` / `ALLOWED_DOMAINS`). Group updates take effect within about 10 minutes. |
| `HTTP 403` on **Refresh tools** (or **Reload custom actions**) | Authorize the connector with an admin account that is a member of `HPC_GROUP` (or in the server's allowlist); the server fetches the tool list using that caller's token. |
| `HTTP 401` or `HTTP 403` ("lacks permissions" / insufficient scope) | Have the user disconnect and reconnect the connector in Gemini Enterprise and approve all requested scopes (`openid email`). Verify `ALLOWED_CLIENT_IDS` matches the connector's OAuth client ID. |
| Confirmation token invalid or rejected on unchanged arguments | Verify `CONFIRMATION_KEY` is mounted from Secret Manager on Cloud Run (at least 16 printable bytes, shared across all instances). Tokens expire after 15 minutes; re-run preview and approve again. |
| `PERMISSION_DENIED` on Cloud Batch, Storage, or Logging | Check IAM roles on `hpc-mcp` (`roles/batch.jobsEditor`, `roles/logging.viewer`, `roles/iam.serviceAccountUser` on `hpc-job`, bucket `objectViewer`) and `hpc-job`, or check VPC-SC audit logs for perimeter denials. End users need no Batch roles. If `PERMISSION_DENIED` comes from the Cloud Storage connector, verify the end user holds `roles/mcp.toolUser` on `$PROJECT_ID`, `roles/storage.objectViewer` on the target bucket (Section 2; intentionally omitted on regulated buckets), and the Section 7 VPC-SC ingress rule. |
| Read tools show permission cards (or `preview_batch_job` missing) | Verify `CONFIRMATION_MODE=platform` (and `READ_ONLY_TOOLS` unset) on Cloud Run, click **Refresh tools** in Gemini Admin Console so all 8 tools are published, then set read tools (`get_batch_job`, `list_batch_jobs`, `get_job_logs`, `list_job_outputs`, `read_output_text`, `preview_batch_job`) to **Allow** and write tools (`submit_batch_job`, `cancel_batch_job`) to **Ask**. |
| Connector unavailable to users or fails to create | In Gemini Admin Console, open **Manage access**, turn it **On**, and click **Save** (**Default = Allow** alone is not enough), then click **Refresh tools**. If creation fails with no error, check `constraints/discoveryengine.managed.disableCustomMcpServerConnector` (Section 5) or ask your Google Cloud account team. |
| `Quota exceeded` or `No capacity` (`error_hint` on `get_batch_job` or HTTP 429 on `submit_batch_job`) | Check regional and global GPU/VM quotas (see Section 4's `--flatten=quotas` commands; drop the `grep` filter for CPU jobs) and request an increase if needed, or try again later / reduce parallelism or GPU count. Cancel any blocked active job via `cancel_batch_job`. |
| `GET /healthz` returns HTTP 404 on Cloud Run | Cloud Run's Google Frontend intercepts `/*z` paths on `*.run.app`. Check server health with `GET /` instead. |

This open-source solution is maintained and released directly from
[`GoogleCloudPlatform/hpc-solutions`](https://github.com/GoogleCloudPlatform/hpc-solutions)
and carries no product SLA. For onboarding or troubleshooting help, contact your
Google Cloud account team or Customer Engineer. Include the browser session URL
(`.../sessions/<id>`), timestamp, and exact error text; do not include
credentials, OAuth secrets, or sensitive data.
