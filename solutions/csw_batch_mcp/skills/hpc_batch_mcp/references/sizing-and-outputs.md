# Machine sizing, cost estimates, and reading outputs

Reference details for choosing VM shapes, interpreting server cost estimates,
polling, debugging failures, and reading outputs.

## Server defaults and caps

Server defaults (an administrator may override `MAX_TASKS`, `MAX_PARALLELISM`,
`MAX_RUN_SECONDS`, `MACHINE_TYPES`, `GPU_MACHINE_TYPES`, `MAX_GPU_TASKS`,
`MAX_GPU_PARALLELISM`, and `MAX_GPU_COST_USD`; the `submit_batch_job` schema
shows this deployment's actual caps and allowed machine types in the argument
descriptions, and validation errors repeat them):

| Parameter | Default | Server range / default cap |
| --- | --- | --- |
| `task_count` | `1` | `1` – `64` (`MAX_TASKS`); GPU jobs: `1` – `4` (`MAX_GPU_TASKS`) |
| `parallelism` | `min(task_count, cap)` | `1` – `16` (`MAX_PARALLELISM`); GPU jobs: `1` – `2` (`MAX_GPU_PARALLELISM`) |
| `machine_type` | First in `MACHINE_TYPES` (default `e2-standard-2`) | Standard x86 CPU shapes (`e2`, `n2`, `n2d`, `c2d`, `c3`, `c3d`, `n4` `-standard-<vCPUs>`), plus opt-in `g2-standard-*` / `a2-highgpu-*` GPU shapes when `GPU_MACHINE_TYPES` is set |
| `spot` | `true` (CPU) / `false` (GPU) | CPU: `true` (Spot) or `false` (Standard); GPU: standard/on-demand only (`spot: true` is rejected) |
| `boot_disk_gb` | `100` (GPU only) | Exposed only when `GPU_MACHINE_TYPES` is set; GPU jobs `100` – `2000` (values below `100` are raised to `100`; rejected on CPU shapes) |
| `max_run_seconds` | `min(1800, MAX_RUN_SECONDS)` | `60` – `3600` (`MAX_RUN_SECONDS`) |
| `max_retry_count` | `1` | `0` – `3` |
| `script` | — | Must fit inside the 44 KiB total serialized-argument cap; mutually exclusive with `container_image`; absent when `ALLOW_SCRIPTS=false`, always rejected on GPU shapes |
| `command` | `[]` | List of at most 64 strings of at most 4 KiB each; used with `container_image` (on `GPU_VM_IMAGE=cos` GPU jobs, must be non-empty and start with an executable without leading/trailing whitespace) |

In every confirmation mode, the whole serialized submit request (job arguments,
token, and any card fields) must stay under 44 KiB, so keep inline scripts well
below 44 KiB. For longer logic, prefer baking the code into a digest-pinned
Artifact Registry image; if you instead stage a script under the same
`input_uri` prefix as the data (a job has one input mount), verify its expected
SHA-256 digest inline with `sha256sum -c` before running it from `$INPUT_DIR` so
the approval card's `Program` digest binds the staged file against modification
between approval and execution.

Resource allocation per VM: for CPU shapes the server requests
`cpuMilli = vCPUs * 1000 - 500` and `memoryMib = vCPUs * 3072` (~3 GiB usable
RAM per vCPU, so one task runs per VM: ~6 GiB on 2 vCPUs, ~12 GiB on 4 vCPUs,
~24 GiB on 8 vCPUs) with Batch's default 30 GB boot disk. For GPU shapes the
server derives `cpuMilli` and `memoryMib` from its built-in GPU shape table,
sets `boot_disk_gb` to at least 100 GB, and sets `--shm-size=8g` on
`g2-standard-4` and `--shm-size=16g` on larger GPU shapes.

## Built-in prices (`us-central1`, USD/VM-hour, as of 2026-10)

List prices built into the server (used for `estimated_max_cost_usd` and pilot
estimates; for CPU shapes outside `us-central1`, the server flags them as a
`us-central1` approximation, while GPU shapes apply the regional factor below).
Other `-standard-N` sizes in the `e2`, `n2`, `n2d` and `c2d` families are priced
per vCPU; `c3`, `c3d` and `n4` have no built-in price, so platform-mode
deployments can't enable them:

| Machine | vCPUs | Task RAM | Spot | Standard |
| --- | --- | --- | --- | --- |
| `e2-standard-2` | 2 | ~6 GiB | $0.040 | $0.067 |
| `e2-standard-4` | 4 | ~12 GiB | $0.080 | $0.134 |
| `e2-standard-8` | 8 | ~24 GiB | $0.161 | $0.268 |
| `e2-standard-16` | 16 | ~48 GiB | $0.322 | $0.536 |
| `n2-standard-2` | 2 | ~6 GiB | $0.058 | $0.097 |
| `n2-standard-4` | 4 | ~12 GiB | $0.117 | $0.194 |
| `n2-standard-8` | 8 | ~24 GiB | $0.233 | $0.389 |
| `n2-standard-16` | 16 | ~48 GiB | $0.466 | $0.777 |
| `n2d-standard-2` | 2 | ~6 GiB | $0.039 | $0.085 |
| `n2d-standard-4` | 4 | ~12 GiB | $0.078 | $0.169 |
| `n2d-standard-8` | 8 | ~24 GiB | $0.155 | $0.338 |
| `n2d-standard-16` | 16 | ~48 GiB | $0.311 | $0.676 |
| `n2d-standard-32` | 32 | ~96 GiB | $0.621 | $1.352 |
| `n2d-standard-48` | 48 | ~144 GiB | $0.932 | $2.028 |
| `n2d-standard-64` | 64 | ~192 GiB | $1.242 | $2.704 |
| `c2d-standard-8` | 8 | ~24 GiB | $0.176 | $0.363 |
| `c2d-standard-16` | 16 | ~48 GiB | $0.351 | $0.726 |

Default `MACHINE_TYPES` enables `e2-standard-2/4/8` and `n2-standard-2/4/8`.
Choose `e2-standard-2` for light I/O or short scripts, `e2-standard-4` or
`n2-standard-4` for typical CPU-bound tools, and 8+ vCPUs only when the tool
scales across threads or needs more memory. Use `spot: false` when a task runs
close to the 1-hour cap without checkpointing or if the pilot was preempted.

### GPU shapes (opt-in via `GPU_MACHINE_TYPES`, on-demand only)

On-demand (standard) `us-central1` USD/VM-hour list prices (machine + attached
GPUs, as of 2026-10). Outside `us-central1`, the server applies a conservative
regional factor (`1.25x` default; `1.3x` in `asia-northeast1`/`3`, `1.4x` in
`europe-west6`, `1.65x` in `me-central2`):

| Machine | GPU | Task CPU / RAM | Standard (on-demand) |
| --- | --- | --- | --- |
| `g2-standard-4` | 1x NVIDIA L4 | 3.5 vCPU / 12 GiB | $0.707 |
| `g2-standard-8` | 1x NVIDIA L4 | 7.5 vCPU / 24 GiB | $0.854 |
| `g2-standard-12` | 1x NVIDIA L4 | 11.5 vCPU / 36 GiB | $1.001 |
| `g2-standard-16` | 1x NVIDIA L4 | 15.5 vCPU / 48 GiB | $1.147 |
| `g2-standard-24` | 2x NVIDIA L4 | 23.5 vCPU / 72 GiB | $2.001 |
| `g2-standard-32` | 1x NVIDIA L4 | 31.5 vCPU / 96 GiB | $1.735 |
| `g2-standard-48` | 4x NVIDIA L4 | 47.5 vCPU / 144 GiB | $4.002 |
| `g2-standard-96` | 8x NVIDIA L4 | 95.5 vCPU / 288 GiB | $8.003 |
| `a2-highgpu-1g` | 1x NVIDIA A100 40GB | 11.5 vCPU / 76 GiB | $3.673 |
| `a2-highgpu-2g` | 2x NVIDIA A100 40GB | 23.5 vCPU / 152 GiB | $7.347 |
| `a2-highgpu-4g` | 4x NVIDIA A100 40GB | 47.5 vCPU / 304 GiB | $14.694 |
| `a2-highgpu-8g` | 8x NVIDIA A100 40GB | 95.5 vCPU / 608 GiB | $29.387 |

## Cost ceiling and pilot-based estimates

The server computes up to two cost figures in `summary`:

-   **Ceiling (`estimated_max_cost_usd` / `estimated_max_cost_display`):**
    `task_count * (max_run_seconds / 3600) * rate * (1 + max_retry_count)`.
    In platform mode, every allowed machine type is priced and you pass
    `max_cost_usd` equal to `summary.estimated_max_cost_usd` on
    `submit_batch_job` (any smaller number is rejected). In chat mode, a
    configured machine type outside the built-in table omits the ceiling fields;
    note that to the user rather than inventing a figure.
-   **Pilot estimate (when `pilot_job_id` names a `SUCCEEDED` job you own):**
    `per_task_seconds = pilot_run_seconds / pilot_waves`,
    `estimated_wall_time_seconds = ceil(task_count / parallelism) *
    per_task_seconds`, and `estimated_cost_usd = task_count *
    (per_task_seconds / 3600) * rate`.
    -   Keep `machine_type`, `spot`, and per-task work identical between pilot
        and main job; otherwise `summary.warnings` warns that runtime or retries
        may differ, or the scaled estimate will be wrong.
    -   Size `max_run_seconds` to roughly `2x`–`3x` the measured per-task
        runtime (keep at least 300 s as a practical floor; note Cloud Batch
        enforces `max_run_seconds` on task execution time rather than VM boot
        and GPU driver setup), within the server cap.
    -   If `pilot_job_id` is not `SUCCEEDED` or has no valid `runDuration`,
        `summary.pilot.usable` is `false` (the `Estimate` card field reads
        `none (pilot ... not usable)`) — do not proceed with an unmeasured
        main job until a pilot succeeds.
    -   If `summary.warnings` reports the pilot exceeding `max_run_seconds`
        (card `Estimate` ends with `timeout warning`), raise `max_run_seconds`
        and preview again.

## Monitoring and debugging failures

-   **Polling:** `submit_batch_job` and `get_batch_job` return `next_step` while
    state is non-terminal (`QUEUED`, `SCHEDULED`, `RUNNING`,
    `CANCELLATION_IN_PROGRESS`). Keep polling `get_batch_job` every 15–30 s
    until `SUCCEEDED`, `FAILED`, `CANCELLED`, or `DELETION_IN_PROGRESS` — unless
    `get_batch_job` returns `error_hint` and `next_step` tells you to stop
    polling on a quota or capacity block. On a quota/capacity block, do **not** retry automatically
    or submit a duplicate job; report `error_hint` to the user/admin and offer
    to cancel the blocked job with `cancel_batch_job`.
-   **On `FAILED`:**
    1.  Inspect `error_hint`, `recent_events`, and `task_states` from
        `get_batch_job`. If `error_hint` reports quota exceeded or no capacity,
        do not retry automatically.
    2.  Call `get_job_logs` with `{"job_id": "...", "errors_only": true}` first,
        then without `errors_only` (and with `task_index` for a failed task,
        `limit` up to 200).
    3.  `get_job_logs` reads `batch_task_logs` (task stdout/stderr) only, not
        `batch_agent_logs`. If `entries` is empty, check `recent_events`:
        startup failures without task logs usually mean an unreachable container
        registry (no NAT), a disallowed/missing image, a GPU driver-install
        failure, or a bucket mount error.
    4.  Report the root cause and propose a fix. Get fresh approval for any new
        job. Stop after 3 failed attempts for the same cause and report all
        errors tried.
-   **On exit code 50005 (task hit `max_run_seconds`):** read that task's logs
    (`get_job_logs` with `task_index`) to see how far it got. Resubmit with a
    limit scaled from the measured progress (within the server cap), split the
    work into more tasks, or fix the stall first. Never resubmit unchanged.

## Inspecting inputs with the Cloud Storage connector

When the Cloud Storage connector is attached, use its read-only tools to list
objects and read small non-regulated inputs instead of launching a Batch job
just to read them:

-   `list_objects` (`bucketName`, `prefix`): list object names and sizes under a
    prefix before planning a job or checking an input folder.
-   `get_object_metadata` (`bucketName`, `objectName`): check an object's size
    before reading it.
-   `read_object` (`bucketName`, `objectName`): fetch small non-regulated inputs
    or helper files up to 8 MiB (`8,388,608` bytes). Leave objects over 8 MiB in
    GCS and process them in a Batch job.

Keep `read_output_text` for outputs of your own Batch jobs (step 2 below).
Follow the regulated-data safeguard in `SKILL.md` for `read_object`,
`read_output_text`, and job stdout/stderr alike.

## Reading and aggregating outputs

1.  **List first:** Call `list_job_outputs` with `{"job_id": "..."}` (optional
    `limit` 1–1000, default 200). Each entry gives `uri`, `size_bytes`, and
    `fetchable_with_gcs_connector` (`true` when `<= 8 MiB`, with `read_object`
    arguments `bucketName` and `objectName`). If any object exceeds 8 MiB,
    `warning` flags it.
2.  **Read small files inline:** Call `read_output_text` with `job_id`, `uri`
    (must be under that job's `output_uri`), and optional `max_bytes` (default
    64 KiB, max 512 KiB). Check `truncated` and `encoding` (`utf-8` or
    `base64`).
3.  **Whole files up to 8 MiB:** When the Cloud Storage connector is attached
    and you need a non-regulated file (or aggregate summary) larger than 512 KiB
    (up to 8 MiB), use its `read_object` tool.
4.  **Never read or download objects over 8 MiB:** Do not call either the Cloud
    Storage connector's `read_object` (which refuses objects over 8 MiB with
    `Operation was attempted past the valid range.`) or `read_output_text`
    (which only returns a prefix up to 512 KiB) on objects over 8 MiB. Leave
    them in GCS and report their `gs://` URIs, or run a 1-task reduce job
    (mounting the map job's `output_uri` as `input_uri`) that summarizes results
    (or splits non-regulated outputs into `<= 8 MiB` parts).
5.  **Combine multi-task outputs:** If a multi-task job produces a handful of
    small non-regulated text outputs or aggregate summaries of regulated data
    (well under 512 KiB each), read them with `read_output_text` and aggregate
    in the sandbox. For raw regulated outputs, or for many or larger per-task
    outputs, run a 1-task reduce job that mounts the map job's `output_uri` as
    `input_uri` and writes a compact `summary.json` to its own `output_uri`.
