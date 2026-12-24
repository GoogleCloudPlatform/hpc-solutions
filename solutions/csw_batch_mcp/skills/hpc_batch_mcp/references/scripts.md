# Writing safe job scripts and container commands

This reference covers environment variables, required bash safeguards, input
globbing, pilot-safe task sharding, and output layout for `submit_batch_job`.

## Environment variables and mounts

The server configures these variables and GCS FUSE mounts on every task:

| Variable | Value | Notes |
| --- | --- | --- |
| `OUTPUT_DIR` | `/mnt/disks/output` | Writable mount of `<allowed_output_prefix><user_hash>/<subpath>/<job_id>/`. |
| `OUTPUT_URI` | `<allowed_output_prefix><user_hash>/<subpath>/<job_id>/` | Full GCS prefix for this job's outputs (the job's `output_uri` in `get_batch_job`). |
| `BATCH_MCP_JOB_ID` | `<job_id>` | The job's ID. |
| `INPUT_DIR` | `/mnt/disks/input` | Read-only mount of `input_uri` (`-o ro,allow_other`, `--implicit-dirs`). Set only when `input_uri` is given. |
| `INPUT_URI` | `gs://<bucket>/<prefix>/` | Set only when `input_uri` is given. |
| `BATCH_TASK_INDEX` | `0` .. `task_count - 1` | Set by Cloud Batch (0-based). |
| `BATCH_TASK_COUNT` | `task_count` | Set by Cloud Batch. |

-   Do not append `<user_hash>/` or `<job_id>/` to `output_uri`; the server
    anchors `<user_hash>/` right under the configured output location and adds
    `<job_id>/` automatically so every job gets an isolated output prefix.
-   Always pass a **folder prefix** (`gs://bucket/prefix/`) for `input_uri`,
    never a single object URI: the server appends `/` to `input_uri`, so a file
    URI fails validation with `input_uri gs://.../ has no objects`.
-   To chain jobs, pass an earlier job's full `output_uri` (from
    `get_batch_job`, including the anchored `<user_hash>/.../<job_id>/`) as
    `input_uri`.

## Mandatory bash boilerplate

Start every `script` with a shebang, strict mode, `nullglob`, an `ERR` trap, and
a local scratch directory (inside container `command` `["/bin/bash", "-c", ...]`
strings, `command[0]` already selects bash, so start with `set -Eeuo pipefail`
and the same guards):

```bash
#!/bin/bash
set -Eeuo pipefail
shopt -s nullglob
trap 'echo "ERROR: command failed at line $LINENO (exit $?)" >&2' ERR

WORK=/tmp/work
OUT="$OUTPUT_DIR/task-$BATCH_TASK_INDEX"
mkdir -p "$WORK" "$OUT"
```

Why each line matters:

-   `#!/bin/bash`: Cloud Batch runs raw scripts with `/bin/sh` (dash) unless a
    shebang is present. The server prepends `#!/bin/bash` to `script` if
    omitted; always write it explicitly so the script is self-contained.
-   `set -Eeuo pipefail`: fails on errors, unset variables, and pipeline
    failures, and propagates the `ERR` trap into functions and subshells.
-   `shopt -s nullglob`: prevents unmatched globs from expanding to literal
    patterns (such as `*.fa`) that cause confusing errors or silent skips under
    `set -euo pipefail`.
-   `trap ... ERR`: prints the failing line number to stderr (visible in
    `get_job_logs`) so failures are never silent.

## Guarding input globs (avoid silent empty runs)

With `shopt -s nullglob`, an unmatched pattern expands to zero elements. Always
collect matched files into an array and **fail loudly** if the array is empty:

```bash
inputs=("$INPUT_DIR"/*.fasta "$INPUT_DIR"/*.fa)
if (( ${#inputs[@]} == 0 )); then
  echo "ERROR: no .fasta or .fa files found in $INPUT_DIR" >&2
  ls -la "$INPUT_DIR" >&2 || true
  exit 1
fi
```

Never write `for f in "$INPUT_DIR"/*.fasta; do ...` without `shopt -s nullglob`
and an explicit count check — a typo in the extension or subdirectory would
otherwise exit 0 with no outputs, or abort silently inside a subshell.

### POSIX `sh` fallback

If a container image lacks `/bin/bash` and you must run
`["/bin/sh", "-c", ...]`, do **not** use `shopt -s nullglob` or bash arrays
(dash exits 127 on `shopt`). Use POSIX guards instead:

```sh
set -eu
count=0
for f in "$INPUT_DIR"/*.fasta "$INPUT_DIR"/*.fa; do
  [ -e "$f" ] || continue
  count=$((count + 1))
  # Process "$f"
done
[ "$count" -gt 0 ] || { echo "ERROR: no .fasta or .fa files in $INPUT_DIR" >&2; exit 1; }
```

## Pilot-safe sharding across tasks

The server's pilot estimate (`pilot_job_id`) assumes each main task does the
**same amount of work** as the 1-task pilot (`task_count * per_task_seconds *
rate`). If a script shards by `BATCH_TASK_COUNT`, a 1-task pilot runs with
`BATCH_TASK_COUNT=1` and processes **every** input instead of one shard, which
inflates the cost estimate by roughly `task_count` times.

Instead, shard by a fixed `SHARDS` equal to the planned main job's `task_count`
(keep `SHARDS <=` number of inputs) and assert that `BATCH_TASK_COUNT` is either
`1` (pilot) or `SHARDS` (main job) so inputs can never be dropped silently:

```bash
SHARDS=16  # Planned main job task_count (keep <= number of inputs).
(( BATCH_TASK_COUNT == 1 || BATCH_TASK_COUNT == SHARDS )) || {
  echo "ERROR: BATCH_TASK_COUNT ($BATCH_TASK_COUNT) != SHARDS ($SHARDS)" >&2
  exit 1
}

mapfile -t all_inputs < <(printf '%s\n' "${inputs[@]}" | LC_ALL=C sort)
n=${#all_inputs[@]}
matched=0
for (( i = BATCH_TASK_INDEX; i < n; i += SHARDS )); do
  f="${all_inputs[i]}"
  base="$(basename "$f")"
  # Process "$f" into "$WORK/$base.out"
  matched=$((matched + 1))
done
if (( matched == 0 )); then
  echo "WARNING: task $BATCH_TASK_INDEX had no assigned inputs ($n total, SHARDS=$SHARDS)" >&2
fi
```

The exact same script runs shard 0 during the 1-task pilot (`task_count: 1`)
and shards `0..SHARDS-1` during the main job (`task_count: SHARDS`). If you
change `task_count` after the pilot, update `SHARDS` and re-run the pilot so
the estimate matches and the guard passes. For single-file jobs or simulations
without per-file sharding, have the pilot run the same per-task slice or
iteration count as one main task, and derive a deterministic seed from
`BATCH_TASK_INDEX` (for example `SEED=$((1000 + BATCH_TASK_INDEX))`) recorded in
each task's output. If each task runs `R` replicates and the tool increments
the seed per replicate (for example IQ-TREE bootstrap with `-seed`), space the
seeds by `R` (`SEED=$((1000 + BATCH_TASK_INDEX * R))`) so tasks don't repeat
each other's replicates.

## Retries, idempotency, and scratch space

-   **Retries run on any non-zero exit:** The server sets `maxRetryCount`
    (default 1, range 0–3) without restricting retries to Spot preemption
    (exit code 50001). On a 1-task pilot, consider `max_retry_count: 0` so a
    script bug fails fast instead of running twice.
-   **Write locally first:** Write working files and outputs to `/tmp/work`,
    then copy finished files to `$OUT` at the end of the task. That keeps GCS
    FUSE writes clean and prevents a retried task from leaving partial files.
-   **Boot disk is 30 GB on CPU shapes (100–2,000 GB on GPU shapes):** Batch's
    default CPU boot disk leaves roughly 25 GB free in `/tmp` (less after
    pulling a large container image; GPU jobs start at 100 GB via
    `boot_disk_gb`). Clean up temporary files inside loops when processing many
    items, and check `df -h` in the pilot if working files exceed a few
    gigabytes.
-   **Copy large single inputs locally only if they fit:** Reading small or
    sequential files directly from `$INPUT_DIR` via GCS FUSE is fine; for
    random-access binary inputs under ~10 GB, copy them to `/tmp/work` first.

## Container `command` pattern

When using `container_image` with an image that has `/bin/bash` and no fixed
entrypoint, pass the script as one `-c` string inside `command` (at most 64 list
entries). Replace `:<tag>` with the exact `:<tag>` or
`@sha256:<64-hex-digest>` from the user:

```json
{
  "container_image": "mirror.gcr.io/staphb/iqtree2:<tag>",
  "command": [
    "/bin/bash",
    "-c",
    "set -Eeuo pipefail\nshopt -s nullglob\ntrap 'echo \"ERROR: line $LINENO (exit $?)\" >&2' ERR\ninputs=(\"$INPUT_DIR\"/*.fasta)\n(( ${#inputs[@]} > 0 )) || { echo 'ERROR: no fasta files' >&2; exit 1; }\nmkdir -p /tmp/work \"$OUTPUT_DIR/task-$BATCH_TASK_INDEX\"\ncp \"${inputs[0]}\" /tmp/work/aln.fasta\niqtree2 -s /tmp/work/aln.fasta -pre /tmp/work/run -nt AUTO\ncp /tmp/work/run.* \"$OUTPUT_DIR/task-$BATCH_TASK_INDEX/\""
  ]
}
```

## Shaping outputs for reading back

Plan output sizes before running the job:

-   Write a compact plain-text or JSON summary (well under 512 KiB) such as
    `$OUTPUT_DIR/summary.json` (in a 1-task or reduce job) so `read_output_text`
    can return it whole in one call.
-   Keep any file you plan to fetch via the Cloud Storage connector at or below
    8 MiB. If a result file over 8 MiB and up to 1 GiB must be fetched into the
    sandbox, stage compressed 8,000,000-byte parts in `$WORK/parts` and copy
    them to `$OUTPUT_DIR/parts/` with `SHA256SUMS` written last:

    ```bash
    mkdir -p "$WORK/parts" "$OUTPUT_DIR/parts"
    gzip -1 -c "$WORK/result.tsv" | split -b 8000000 -d -a 4 - "$WORK/parts/result.tsv.gz.part"
    (cd "$WORK" && sha256sum parts/result.tsv.gz.part* > "$WORK/SHA256SUMS")
    cp "$WORK"/parts/result.tsv.gz.part* "$OUTPUT_DIR/parts/"
    cp "$WORK/SHA256SUMS" "$OUTPUT_DIR/SHA256SUMS"
    ```

-   Leave large artifacts (> 8 MiB when not split, or > 1 GiB) in the bucket
    and report their `gs://` URIs.
-   Always double-quote file paths (`"$f"`) and never pass untrusted filenames
    or file contents to `eval` or unquoted shell commands.
