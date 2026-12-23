# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Execution engine implementations for AlphaEvolve (Cloud Batch and Slurm)."""

import asyncio
import inspect
import json
import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

from google.cloud import pubsub_v1

from .cloud_batch import BatchClient
from .config import ControllerConfig
from .engine import ExecutionEngine
from .experiment import AlphaEvolveExperiment
from .slurm import SlurmClient
from .utils import (
    create_full_programs_path,
    delete_file_from_gcs,
    delete_prefix_from_gcs,
    get_job_id_from_program_name,
    list_files_with_prefix_gcs,
    read_file_from_gcs,
    read_raw_text_from_gcs,
    sanitize_slurm_candidate_id,
    upload_entire_payload_gcs,
    write_file_to_gcs,
)
from .workers import ResultsListener

logger = logging.getLogger(__name__)


class DistributedEngine(ExecutionEngine):
  """Distributed execution using Google Cloud Pub/Sub and Cloud Batch.

  Supports batch_params dictionary for on-demand worker provisioning
  (e.g., Cloud Batch).
  """

  def __init__(
      self,
      project_id: str,
      batch_notification_sub: str,
      bucket_name: str,
      programs_dir: str,
      batch_params: Dict[str, Any],
      user_experiment_name: str,
      delete_succeeded_jobs: bool,
      deployment_name: str = "alpha-evolve",
  ):
    """Initializes the DistributedEngine.

    Args:
      project_id: Google Cloud Project ID.
      batch_notification_sub: Pub/Sub subscription name for receiving batch job
        state changes.
      bucket_name: GCS bucket name for storing program data.
      programs_dir: The directory to save the programs to.
      batch_params: Arguments natively mapped explicitly into
        `create_batch_job`.
      user_experiment_name: The name of the user experiment.
      delete_succeeded_jobs: Whether to delete batch jobs after successful
        processing.
      deployment_name: The name of the deployment used for worker job prefixing.
    """
    self.project_id = project_id
    self.batch_notification_sub_name = batch_notification_sub

    self.batch_params = batch_params
    self.batch_client = BatchClient()

    self.subscriber = pubsub_v1.SubscriberClient()
    self.batch_notification_sub_path = self.subscriber.subscription_path(
        self.project_id, self.batch_notification_sub_name
    )

    self.listener_future = None
    self.bucket_name = bucket_name
    self.programs_dir = programs_dir
    self.user_experiment_name = user_experiment_name
    self.delete_succeeded_jobs = delete_succeeded_jobs
    self.deployment_name = deployment_name

  def configure_evaluator(
      self,
      client_evaluator_script: Optional[str],
      client_evaluator_method: str,
      region: Optional[str] = None,
  ) -> None:
    """Stores evaluator entrypoint settings inside `batch_params`."""
    self.batch_params.update({
        "client_evaluator_script": client_evaluator_script,
        "client_evaluator_method": client_evaluator_method,
        "region": region,
    })

  async def start(self, experiment: AlphaEvolveExperiment):
    """Starts the results listener for the distributed engine.

    Args:
      experiment: The AlphaEvolveExperiment instance.
    """
    logger.info("Starting DistributedEngine on project %s.", self.project_id)
    listener = ResultsListener(
        experiment,
        self.subscriber,
        self.batch_notification_sub_path,
        self.bucket_name,
        self.programs_dir,
        self.batch_client,
        self.user_experiment_name,
        self.delete_succeeded_jobs,
    )
    self.listener_future = listener.start()

  async def dispatch(self, program: Dict[str, Any]):
    """Dispatches a program via GCS staging and Cloud Batch.

    Args:
      program: The program to dispatch.
    """
    candidate_program_id = program.get("name", "unknown").split("/")[-1]
    job_prefix = f"{self.deployment_name}-workers"
    job_id = get_job_id_from_program_name(candidate_program_id, job_prefix)

    # 1. Publish payload to GCS Bucket FIRST before provisioning worker VM.
    try:
      data = json.dumps(program).encode("utf-8")
      upload_entire_payload_gcs(
          self.bucket_name,
          self.programs_dir,
          job_id,
          candidate_program_id,
          data,
          self.user_experiment_name,
      )
      logger.info(
          "Successfully staged program %s payload to GCS Bucket.",
          candidate_program_id,
      )
    except Exception as e:
      logger.error(
          "GCS BUCKET PUBLISH FAILURE for program %s: %s",
          candidate_program_id,
          e,
      )
      raise

    # 2. Provision Worker via Cloud Batch
    logger.info("Executing create_batch_job for %s", candidate_program_id)
    try:
      if inspect.iscoroutinefunction(self.batch_client.create_batch_job):
        await self.batch_client.create_batch_job(
            job_id=job_id,
            candidate_program_id=candidate_program_id,
            **self.batch_params,
        )
      else:
        await asyncio.to_thread(
            self.batch_client.create_batch_job,
            job_id=job_id,
            candidate_program_id=candidate_program_id,
            **self.batch_params,
        )
    except Exception as e:
      logger.error(
          "PRE-DISPATCH FAILURE: Could not provision Cloud Batch job for %s. Error: %s",
          candidate_program_id,
          e,
          exc_info=True,
      )
      # Cleanup staged GCS payload directory on provisioning failure
      blob_path = create_full_programs_path(
          self.user_experiment_name, self.programs_dir, job_id
      )
      delete_file_from_gcs(self.bucket_name, blob_path)
      raise

  async def stop(self):
    """Stops the results listener."""
    logger.info("Stopping DistributedEngine.")
    if self.listener_future:
      self.listener_future.cancel()
      self.listener_future = None


class SlurmEngine(ExecutionEngine):
  """Distributed execution on a Slurm cluster via `slurmrestd` and Pub/Sub.

  Stages candidate programs and epilog markers to GCS (mounted via GCSFuse on
  Slurm nodes), submits evaluator jobs via `SlurmClient` (`slurmrestd` REST
  API), collects completion events via `ResultsListener`, and runs a periodic
  watchdog loop using REST `list_active_jobs()` to recover jobs whose epilog
  did not fire (e.g. Spot VM preemption or abrupt crash).
  """

  WATCHDOG_INTERVAL_SECS = 60
  WATCHDOG_GRACE_SECS = 90

  def __init__(
      self,
      config: ControllerConfig,
      slurm_client: Optional[SlurmClient] = None,
      subscriber: Optional[Any] = None,
  ):
    """Initializes the SlurmEngine."""
    self.config = config
    self.slurm_client = slurm_client or SlurmClient(config)
    self.subscriber = subscriber or pubsub_v1.SubscriberClient()
    self.sub_path = self.subscriber.subscription_path(
        config.project_id, config.pubsub_subscription
    )
    self._active_lock = threading.Lock()
    self._active_jobs: Dict[str, Tuple[Optional[str], float]] = {}
    self._first_missing_at: Dict[str, float] = {}
    self._unresolved_rehydrated: set[str] = set()
    self._needs_initial_rehydration: bool = False
    self._evaluator_script: Optional[str] = None
    self._evaluator_method: str = ""
    self._listener: Optional[ResultsListener] = None
    self._listener_future = None
    self._watchdog_task: Optional[asyncio.Task[Any]] = None

  def configure_evaluator(
      self,
      client_evaluator_script: Optional[str],
      client_evaluator_method: str,
      region: Optional[str] = None,
  ) -> None:
    """Stores evaluator entrypoint settings passed to each Slurm job."""
    del region
    self._evaluator_script = client_evaluator_script
    self._evaluator_method = client_evaluator_method

  def _marker_prefix(self) -> str:
    return f"{self.config.user_experiment_name}/.ae_slurm_meta/"

  def _marker_blob(self, job_id: str) -> str:
    return f"{self._marker_prefix()}{job_id}.json"

  def _resolve_rehydrated_markers_sync(
      self, job_ids: list[str], *, allow_insert: bool
  ) -> int:
    """Resolves `slurm_job_id` for rehydrated markers, retrying on errors."""
    if not job_ids:
      return 0
    active_by_name: Optional[Dict[str, str]] = None
    active_lookup_failed = False
    rehydrated = 0
    now = time.monotonic()

    for job_id in job_ids:
      slurm_job_id = ""
      read_failed = False
      blob_name = self._marker_blob(job_id)
      try:
        marker = read_file_from_gcs(self.config.bucket_name, blob_name)
        if isinstance(marker, dict):
          slurm_job_id = str(marker.get("slurm_job_id") or "").strip()
      except Exception as e:
        read_failed = True
        logger.warning(
            "Failed to read Slurm marker gs://%s/%s during rehydration: %s",
            self.config.bucket_name,
            blob_name,
            e,
        )
      if not slurm_job_id:
        if active_by_name is None and not active_lookup_failed:
          try:
            if hasattr(self.slurm_client, "list_active_jobs_by_name"):
              active_by_name = self.slurm_client.list_active_jobs_by_name()
            else:
              active_by_name = {}
          except Exception as e:
            active_lookup_failed = True
            logger.warning(
                "Could not query active Slurm jobs by name during "
                "rehydration: %s",
                e,
            )
        if active_by_name is not None:
          slurm_job_id = active_by_name.get(job_id, "")

      unresolved = not slurm_job_id and (read_failed or active_lookup_failed)
      with self._active_lock:
        if job_id not in self._active_jobs:
          if not allow_insert:
            self._unresolved_rehydrated.discard(job_id)
            continue
          self._active_jobs[job_id] = (None if unresolved else slurm_job_id, now)
          rehydrated += 1
        elif job_id in self._unresolved_rehydrated:
          self._active_jobs[job_id] = (None if unresolved else slurm_job_id, now)
        else:
          # Already tracked by dispatch() or already resolved; leave untouched.
          continue
        if slurm_job_id and hasattr(self.slurm_client, "register_job"):
          self.slurm_client.register_job(job_id, slurm_job_id)
        if unresolved:
          self._unresolved_rehydrated.add(job_id)
        else:
          self._unresolved_rehydrated.discard(job_id)
    return rehydrated

  def _rehydrate_active_jobs_sync(self) -> int:
    """Rehydrates `_active_jobs` from persisted `.ae_slurm_meta` GCS markers."""
    marker_prefix = self._marker_prefix()
    expected_prefix = f"{self.config.deployment_name}-workers-"
    try:
      blob_names = list_files_with_prefix_gcs(
          self.config.bucket_name, marker_prefix
      )
    except Exception as e:
      self._needs_initial_rehydration = True
      logger.warning(
          "Could not list Slurm marker blobs under gs://%s/%s on start: %s",
          self.config.bucket_name,
          marker_prefix,
          e,
      )
      return 0

    self._needs_initial_rehydration = False
    candidates = []
    for blob_name in blob_names:
      if not blob_name.startswith(marker_prefix) or not blob_name.endswith(
          ".json"
      ):
        continue
      job_id = blob_name[len(marker_prefix) : -len(".json")]
      if not job_id.startswith(expected_prefix) or "/" in job_id:
        continue
      candidates.append(job_id)

    return self._resolve_rehydrated_markers_sync(candidates, allow_insert=True)

  def _mark_job_done(self, job_id: str) -> None:
    with self._active_lock:
      self._active_jobs.pop(job_id, None)
      self._first_missing_at.pop(job_id, None)
      self._unresolved_rehydrated.discard(job_id)
    if hasattr(self.slurm_client, "forget_job"):
      self.slurm_client.forget_job(job_id)
    # Clean up the marker from the controller SA even when job_id was not in
    # _active_jobs (e.g., an in-flight job completing after controller resume)
    # so read-only evaluator mounts of .ae_slurm_meta do not leak marker blobs.
    try:
      delete_file_from_gcs(self.config.bucket_name, self._marker_blob(job_id))
    except Exception as e:
      logger.debug("Best-effort marker cleanup failed for %s: %s", job_id, e)

  async def start(self, experiment: AlphaEvolveExperiment):
    """Rehydrates markers, then starts Pub/Sub ResultsListener and watchdog."""
    logger.info("Starting SlurmEngine on project %s.", self.config.project_id)
    rehydrated = await asyncio.to_thread(self._rehydrate_active_jobs_sync)
    if rehydrated:
      logger.info(
          "Rehydrated %d in-flight Slurm job marker(s) from GCS.", rehydrated
      )
    self._listener = ResultsListener(
        experiment=experiment,
        subscriber=self.subscriber,
        batch_notification_subscription=self.sub_path,
        bucket_name=self.config.bucket_name,
        programs_dir=self.config.programs_dir,
        batch_client=self.slurm_client,
        user_experiment_name=self.config.user_experiment_name,
        delete_succeeded_jobs=False,
        expected_job_prefix=f"slurm/{self.config.deployment_name}-workers-",
        on_job_done=self._mark_job_done,
    )
    self._listener_future = self._listener.start()
    self._watchdog_task = asyncio.create_task(self._watchdog_loop())

  async def dispatch(self, program: Dict[str, Any]):
    """Stages candidate payload + epilog marker to GCS and submits via REST API."""
    if not self.config.pubsub_topic:
      raise ValueError(
          "Pub/Sub topic is required in Slurm mode (_PUBSUB_TOPIC) to write "
          "epilog completion markers."
      )

    candidate_id = program.get("name", "unknown").split("/")[-1]
    # Construct Slurm job_id directly without Cloud Batch's 62-char truncation
    # so long deployment names never collide candidates or mismatch expected_job_prefix.
    # Preserve original casing so duplicate-evaluation checks match results.csv.
    safe_candidate_id = sanitize_slurm_candidate_id(candidate_id)
    job_id = f"{self.config.deployment_name}-workers-{safe_candidate_id}"
    marker_blob = self._marker_blob(job_id)
    candidate_prefix = create_full_programs_path(
        self.config.user_experiment_name, self.config.programs_dir, job_id
    )
    candidate_dir = f"{self.config.mount_path}/{candidate_prefix}"

    # 1. Stage candidate JSON and epilog marker BEFORE submission so fast
    #    failures are always observable by epilog_pubsub.sh.
    await asyncio.to_thread(
        upload_entire_payload_gcs,
        self.config.bucket_name,
        self.config.programs_dir,
        job_id,
        candidate_id,
        json.dumps(program).encode("utf-8"),
        self.config.user_experiment_name,
    )
    marker_payload = json.dumps({
        "job_id": job_id,
        "pubsub_topic": self.config.pubsub_topic,
        "project_id": self.config.project_id,
        "candidate_dir": candidate_dir,
    })
    try:
      await asyncio.to_thread(
          write_file_to_gcs,
          self.config.bucket_name,
          marker_blob,
          marker_payload,
          raise_on_error=True,
      )
    except Exception:
      await asyncio.to_thread(
          delete_prefix_from_gcs, self.config.bucket_name, candidate_prefix
      )
      raise

    # 2. Register job_id as pending BEFORE submission so fast completions that
    #    arrive before submit_job returns still clean up the marker and do not
    #    leave a finished job stuck in _active_jobs.
    with self._active_lock:
      self._active_jobs[job_id] = (None, time.monotonic())

    submit_task = asyncio.create_task(
        asyncio.to_thread(
            self.slurm_client.submit_job,
            job_id,
            safe_candidate_id,
            self._evaluator_script,
            self._evaluator_method,
        )
    )
    marker_update_task: Optional[asyncio.Task[Any]] = None
    cleanup_delete_task: Optional[asyncio.Task[Any]] = None
    try:
      slurm_job_id = await asyncio.shield(submit_task)
      already_done = False
      with self._active_lock:
        if job_id in self._active_jobs:
          self._active_jobs[job_id] = (slurm_job_id, time.monotonic())
        else:
          already_done = True
      if already_done:
        if hasattr(self.slurm_client, "forget_job"):
          self.slurm_client.forget_job(job_id)
      else:
        # Persist the numeric slurm_job_id into the GCS marker so a resumed
        # controller can reconcile preemption/NODE_FAIL via slurmdb/slurm.
        updated_marker = json.dumps({
            "job_id": job_id,
            "slurm_job_id": slurm_job_id,
            "pubsub_topic": self.config.pubsub_topic,
            "project_id": self.config.project_id,
            "candidate_dir": candidate_dir,
        })
        marker_update_task = asyncio.create_task(
            asyncio.to_thread(
                write_file_to_gcs,
                self.config.bucket_name,
                marker_blob,
                updated_marker,
                raise_on_error=False,
            )
        )
        try:
          await asyncio.shield(marker_update_task)
        except Exception as marker_err:
          logger.debug(
              "Best-effort slurm_job_id marker update failed for %s: %s",
              job_id,
              marker_err,
          )
        with self._active_lock:
          still_tracked = job_id in self._active_jobs
        if not still_tracked:
          cleanup_delete_task = asyncio.create_task(
              asyncio.to_thread(
                  delete_file_from_gcs, self.config.bucket_name, marker_blob
              )
          )
          try:
            await asyncio.shield(cleanup_delete_task)
          except Exception as cleanup_err:
            logger.debug(
                "Post-update marker cleanup failed for %s: %s",
                job_id,
                cleanup_err,
            )
    except asyncio.CancelledError:
      logger.warning(
          "Slurm dispatch cancelled mid-submit for %s (job_id=%s); cleaning up.",
          candidate_id,
          job_id,
      )
      submitted_id: Optional[str] = None
      try:
        submitted_id = await submit_task
      except Exception as submit_err:
        logger.debug(
            "In-flight submit_job failed during cancellation for %s: %s",
            job_id,
            submit_err,
        )
      if marker_update_task is not None:
        try:
          await marker_update_task
        except Exception as marker_err:
          logger.debug(
              "In-flight marker update failed during cancellation for %s: %s",
              job_id,
              marker_err,
          )
      if cleanup_delete_task is not None:
        try:
          await cleanup_delete_task
        except Exception as cleanup_err:
          logger.debug(
              "In-flight post-update marker cleanup failed for %s: %s",
              job_id,
              cleanup_err,
          )
      with self._active_lock:
        still_active = self._active_jobs.pop(job_id, None) is not None
        self._first_missing_at.pop(job_id, None)
      if still_active:
        if submitted_id:
          try:
            await asyncio.to_thread(
                self.slurm_client.cancel_jobs, [submitted_id]
            )
          except Exception as cancel_err:
            logger.warning(
                "Failed to cancel orphaned Slurm job %s (%s) after dispatch cancellation: %s",
                submitted_id,
                job_id,
                cancel_err,
            )
        if hasattr(self.slurm_client, "forget_job"):
          self.slurm_client.forget_job(job_id)
        try:
          await asyncio.to_thread(
              delete_prefix_from_gcs, self.config.bucket_name, candidate_prefix
          )
          await asyncio.to_thread(
              delete_file_from_gcs, self.config.bucket_name, marker_blob
          )
        except Exception as cleanup_err:
          logger.warning(
              "Failed to clean up staged GCS files for cancelled %s: %s",
              job_id,
              cleanup_err,
          )
      else:
        if marker_update_task is not None and cleanup_delete_task is None:
          try:
            await asyncio.to_thread(
                delete_file_from_gcs, self.config.bucket_name, marker_blob
            )
          except Exception as cleanup_err:
            logger.debug(
                "Cancellation marker cleanup failed for %s: %s",
                job_id,
                cleanup_err,
            )
        if hasattr(self.slurm_client, "forget_job"):
          self.slurm_client.forget_job(job_id)
      raise
    except Exception as e:
      with self._active_lock:
        self._active_jobs.pop(job_id, None)
        self._first_missing_at.pop(job_id, None)
      logger.error(
          "PRE-DISPATCH FAILURE: Could not submit Slurm job for %s (job_id=%s): %s",
          candidate_id,
          job_id,
          e,
          exc_info=True,
      )
      await asyncio.to_thread(
          delete_prefix_from_gcs, self.config.bucket_name, candidate_prefix
      )
      await asyncio.to_thread(
          delete_file_from_gcs, self.config.bucket_name, marker_blob
      )
      raise

  async def _check_missing_jobs(self) -> None:
    """Checks tracked jobs against `slurmrestd` and recovers unnotified completions."""
    if self._listener is None:
      return
    if self._needs_initial_rehydration:
      await asyncio.to_thread(self._rehydrate_active_jobs_sync)
    else:
      with self._active_lock:
        unresolved = list(self._unresolved_rehydrated)
      if unresolved:
        await asyncio.to_thread(
            self._resolve_rehydrated_markers_sync,
            unresolved,
            allow_insert=False,
        )
    with self._active_lock:
      if not self._active_jobs:
        return

    active_ids = await asyncio.to_thread(self.slurm_client.list_active_jobs)
    now = time.monotonic()
    missing = []
    with self._active_lock:
      for jid, (sid, _ts) in self._active_jobs.items():
        if sid is None:
          continue
        if sid in active_ids:
          self._first_missing_at.pop(jid, None)
          continue
        first_missing = self._first_missing_at.setdefault(jid, now)
        if (now - first_missing) >= self.WATCHDOG_GRACE_SECS:
          missing.append((jid, sid))

    for job_id, slurm_job_id in missing:
      with self._active_lock:
        if job_id not in self._active_jobs:
          continue
      exit_blob = (
          f"{create_full_programs_path(self.config.user_experiment_name, self.config.programs_dir, job_id)}"
          "/exit_status.txt"
      )
      try:
        exit_text = await asyncio.to_thread(
            read_raw_text_from_gcs, self.config.bucket_name, exit_blob
        )
      except Exception as e:
        logger.warning(
            "[Watchdog] Transient GCS error reading %s for Slurm job %s "
            "(job_id=%s); will retry on next tick: %s",
            exit_blob,
            slurm_job_id,
            job_id,
            e,
        )
        continue
      state = "SUCCEEDED" if (exit_text or "").strip() == "0" else "FAILED"
      logger.warning(
          "[Watchdog] Slurm job %s (job_id=%s) vanished without Pub/Sub event; "
          "recovering as %s (exit_status=%r).",
          slurm_job_id,
          job_id,
          state,
          (exit_text or "").strip() if exit_text is not None else None,
      )
      try:
        handled = await asyncio.to_thread(
            self._listener.process_job_event,
            f"slurm/{job_id}",
            state,
            slurm_job_id or None,
        )
        if handled:
          await asyncio.to_thread(self._mark_job_done, job_id)
      except Exception as e:
        logger.warning(
            "[Watchdog] Error recovering vanished Slurm job %s "
            "(job_id=%s, state=%s); will retry on next tick: %s",
            slurm_job_id,
            job_id,
            state,
            e,
        )
        continue

  async def _watchdog_loop(self) -> None:
    """Periodically reconciles tracked Slurm jobs against `slurmrestd`."""
    while True:
      await asyncio.sleep(self.WATCHDOG_INTERVAL_SECS)
      try:
        await self._check_missing_jobs()
      except asyncio.CancelledError:
        raise
      except Exception as e:
        logger.warning(
            "[Watchdog] Transient error polling Slurm REST active jobs: %s", e
        )

  async def stop(self):
    """Stops watchdog + Pub/Sub listener, leaving running Slurm jobs active."""
    logger.info("Stopping SlurmEngine.")
    if self._watchdog_task:
      self._watchdog_task.cancel()
      try:
        await self._watchdog_task
      except asyncio.CancelledError:
        pass
      self._watchdog_task = None
    if self._listener_future:
      self._listener_future.cancel()
      self._listener_future = None
    with self._active_lock:
      remaining = len(self._active_jobs)
      self._active_jobs.clear()
      self._unresolved_rehydrated.clear()
    if remaining:
      logger.info(
          "Leaving %d in-flight Slurm evaluator job(s) running so completion"
          " events are delivered via Pub/Sub on resume.",
          remaining,
      )
