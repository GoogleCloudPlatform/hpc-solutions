# Container images and no-internet networking

Most customer-hosted deployments run job VMs with `noExternalIpAddress: true`
(`external_ip: false` in the job summary) and no Cloud NAT. Plan images and
packages around that default.

## What works without Cloud NAT

Through Private Google Access on the job subnet, VMs can reach Google APIs only:

-   **Reachable:** Cloud Storage (`gs://`), Cloud Logging, Cloud Batch, and
    Google container registries — Artifact Registry
    (`REGION-docker.pkg.dev/PROJECT/REPO/IMAGE:TAG` or `@sha256:...`) and
    `mirror.gcr.io` (plus `gcr.io` / `*.gcr.io` / `*.pkg.dev`).
-   **Unreachable (fails or stalls until `max_run_seconds`):** `apt-get` from
    public Debian mirrors, `pip install` from PyPI, `conda` / `mamba`, Docker
    Hub (`docker.io` or `org/image:tag` / bare names like `ubuntu:22.04`),
    `quay.io`, `ghcr.io`, `nvcr.io`, GitHub, and public scientific web APIs
    (RCSB, PubChem, NCBI).

## Choosing `script` vs. `container_image`

`preview_batch_job` and `submit_batch_job` require **exactly one** of `script`
or `container_image`.

### 1. Default VM image (`script`)

Use `script` when the job needs only tools preinstalled on Cloud Batch's default
Debian 12 VM image:

-   Available: `bash`, `python3` (3.11 standard library), `gcloud` (including
    `gcloud storage`), `bq`, `curl`, `jq`, and standard GNU coreutils (`awk`,
    `sed`, `sort`, `gzip`, `split`, `sha256sum`); verify any needed tool on your
    project's default image during the 1-task pilot.
-   Not available: `pip`, `numpy`, `scipy`, `pandas`, compilers (`gcc`), or
    bioinformatics / chemistry packages.
-   Size limit: `script` must fit within the 44 KiB total serialized-argument
    cap.

### 2. Container image (`container_image` + `command`)

Use `container_image` whenever the job needs scientific tools, Python/R
libraries, or compiled binaries not on the default VM image:

-   **Google registry reference required without NAT:** Always pass a full
    image reference with an explicit registry host (for example
    `us-central1-docker.pkg.dev/my-proj/hpc/tool:1.2` or
    `mirror.gcr.io/staphb/iqtree2@sha256:<64-hex-digest>`). The server rejects
    references without a registry host, such as `python:3.11` or
    `staphb/iqtree2:2.2` (`container_image must be a full image reference`).
    Explicit public hosts such as `docker.io/...` or `quay.io/...` pass
    validation unless blocked by `ALLOWED_IMAGE_PREFIXES`, then fail or stall
    at pull time without Cloud NAT. If the user named a Docker Hub image,
    propose the `mirror.gcr.io/` equivalent (`mirror.gcr.io/library/<name>`
    for official images) and confirm it with the user; the pilot proves it
    pulls.
-   **Server allowlist (`ALLOWED_IMAGE_PREFIXES`):** Some deployments restrict
    `container_image` to specific prefixes (for example the customer's Artifact
    Registry repository). If preview rejects an image with `container_image must
    start with one of: ...`, report the allowed prefixes and ask the user for an
    approved image under them.
-   **Pin digests when given:** If the user supplies a `@sha256:...` digest,
    keep it unchanged.
-   **Ask rather than guess:** Never invent an Artifact Registry path or pick an
    unapproved public image. If the user did not name an image and the work
    needs software beyond the default VM image, ask the user which Artifact
    Registry or `mirror.gcr.io` image to use before previewing.
-   **How `command` executes:** The server passes `command` (a list of at most
    64 strings, each at most 4 KiB) to Cloud Batch `container.commands` and
    does **not** expose a separate `entrypoint` field. Keep each `-c` script
    under 4 KiB. For longer logic, prefer baking the code into a digest-pinned
    Artifact Registry image; if you instead stage a script file under the same
    `input_uri` prefix as the data (a job has one input mount), verify its
    expected SHA-256 digest inline in `command` (for example
    `echo "<sha256>  $INPUT_DIR/run.sh" | sha256sum -c - && bash
    "$INPUT_DIR/run.sh"`) so the approval card's `Program` digest binds the
    staged file against overwrite between approval and execution:
    -   For images with **no fixed entrypoint**, pass
        `["/bin/bash", "-c", "<script>"]` (or `["/bin/sh", "-c", "<posix>"]`
        only if the image lacks `/bin/bash`, using
        [the POSIX `sh` fallback](scripts.md#posix-sh-fallback)).
    -   For CPU jobs (and GPU jobs on `GPU_VM_IMAGE=batch-debian`) whose
        **entrypoint is already `/bin/bash` or `/bin/sh`**, pass
        `["-c", "<script>"]` (passing `["/bin/bash", "-c", ...]` would run
        `bash /bin/bash -c ...` and fail). This does **not** apply to GPU jobs
        on Container-Optimized OS (`GPU_VM_IMAGE=cos`, see below).
    -   For CPU jobs (and GPU jobs on `GPU_VM_IMAGE=batch-debian`) with a
        **fixed tool entrypoint**, pass the tool's CLI arguments directly in
        `command`. Verify the entrypoint behavior in the 1-task pilot.
    -   **GPU jobs on Container-Optimized OS (`GPU_VM_IMAGE=cos`):** Cloud Batch
        overrides the container entrypoint with a `/bin/sh` wrapper script that
        exports NVIDIA driver paths and then executes `command` directly.
        Because the wrapper executes `command` rather than passing flags to
        `/bin/sh`, `command` must always be non-empty and start with an
        executable without leading or trailing whitespace (for example
        `["/bin/bash", "-c", "..."]` or `["python3", ...]`) — never empty `[]`
        or flag-only `["-c", "..."]`. Keep CUDA images under
        `ALLOWED_IMAGE_PREFIXES` (such as your project's Artifact Registry or
        Google Deep Learning Containers under
        `us-docker.pkg.dev/deeplearning-platform-release/`), and never pass
        `--gpus all` or install drivers at run time.
-   **Container isolation:** The server automatically mounts `$OUTPUT_DIR`
    (`/mnt/disks/output`) and, when `input_uri` is set, `$INPUT_DIR`
    (`/mnt/disks/input`, read-only, readable by non-root users) into the
    container and sets the environment variables. Host VM tools (`gcloud`,
    `bq`, host `python3`) are not visible inside the container.
-   **Artifact Registry 9.9 GiB layer limit:** Artifact Registry remote
    repositories reject individual container layers over 9.9 GiB
    (`larger than our max limit of 9.9 GiB`). If a pull fails with that error,
    ask the user for a smaller image version or an image copied into a standard
    Artifact Registry repository; do not retry unchanged.

## Runtime package installs

-   **Default rule:** Never run `apt-get`, `pip install`, `conda install`, or
    `curl`/`wget` to external hosts inside a job unless the user explicitly
    confirms the subnet has Cloud NAT (or the summary shows `external_ip: true`
    and the user approves).
-   **If a pilot fails on network access:** `Temporary failure resolving`,
    `Failed to fetch`, `Network is unreachable`, or `context deadline exceeded`
    on an image pull or download confirms there is no internet access. Do not
    retry the same install; ask the user for a prebuilt container image in
    Artifact Registry or `mirror.gcr.io` (and stage any weights or reference
    data in an allowed GCS bucket).
-   **Fail fast on network calls:** If the user confirms Cloud NAT is present
    and a script makes an outbound HTTP call, always pass short connect timeouts
    (for example `curl --connect-timeout 10 --max-time 120` or Python
    `timeout=10`) so an unreachable host fails immediately instead of burning
    `max_run_seconds`.
