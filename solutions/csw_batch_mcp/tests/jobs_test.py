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

"""Unit tests for csw_batch_mcp.jobs (no network)."""

from __future__ import annotations

import dataclasses
import datetime
import http.client
import io
import unittest
from unittest import mock
import urllib.error

from csw_batch_mcp import auth
from csw_batch_mcp import config
from csw_batch_mcp import jobs

_SA_TOK = "SECRET-RUNTIME-SA-TOKEN"

_ENV = {
    "BATCH_PROJECT": "proj",
    "JOB_SERVICE_ACCOUNT": "job@proj.iam.gserviceaccount.com",
    "ALLOWED_BUCKETS": "data-bkt/data/,gs://out-bkt",
    "ALLOWED_CLIENT_IDS": "client-1",
    "ALLOWED_USERS": "u@corp.example",
    "BATCH_NETWORK": "projects/proj/global/networks/default",
    "BATCH_SUBNETWORK": "projects/proj/regions/us-central1/subnetworks/default",
}


def _cfg(**overrides: str) -> config.Config:
  return config.Config.from_env(dict(_ENV, **overrides))


def _job(
    job_id: str = "j1",
    user: str = "u@corp.example",
    created_via: str = jobs.JOB_LABEL,
    output: str | None = None,
    uid: str = "uid-1",
) -> dict[str, object]:
  if output is None:
    output = f"gs://out-bkt/{auth.user_audit_hash(user)}/o/{job_id}/"
  return {
      "name": f"projects/proj/locations/us-central1/jobs/{job_id}",
      "uid": uid,
      "labels": {
          "created-via": created_via,
          "requested-by": jobs.user_label(user),
      },
      "status": {"state": "SUCCEEDED"},
      "taskGroups": [{
          "taskCount": "2",
          "parallelism": "2",
          "taskSpec": {"environment": {"variables": {"OUTPUT_URI": output}}},
      }],
  }


class UserLabelTest(unittest.TestCase):

  def test_distinct_valid_and_matches_audit_hash(self):
    a = jobs.user_label("a.b@corp.example")
    b = jobs.user_label("a_b@corp.example")
    self.assertNotEqual(a, b)
    self.assertTrue(a.endswith("-" + auth.user_audit_hash("a.b@corp.example")))
    for label in (a, b, jobs.user_label("x" * 200 + "@corp.example")):
      self.assertRegex(label, r"^[a-z0-9_-]{1,63}$")
    self.assertEqual(
        jobs.user_label("A@Corp.Example"), jobs.user_label("a@corp.example")
    )


class SummarizeJobTest(unittest.TestCase):

  def test_tolerates_empty_lists_and_missing_fields(self):
    summary = jobs.summarize_job({
        "name": "projects/p/locations/us-central1/jobs/j1",
        "taskGroups": [],
        "allocationPolicy": {"instances": []},
    })
    self.assertEqual(summary["job_id"], "j1")
    self.assertEqual(summary["task_count"], 0)
    self.assertTrue(summary["external_ip"])
    self.assertEqual(summary["recent_events"], [])

  def test_reports_external_ip_and_last_five_events(self):
    no_ext = jobs.summarize_job({
        "name": "x/jobs/j1",
        "allocationPolicy": {
            "network": {"networkInterfaces": [{"noExternalIpAddress": True}]}
        },
        "status": {
            "state": "RUNNING",
            "statusEvents": [
                {"eventTime": f"t{i}", "description": f"e{i}"} for i in range(7)
            ],
        },
    })
    self.assertFalse(no_ext["external_ip"])
    self.assertEqual(
        [e["description"] for e in no_ext["recent_events"]],
        ["e2", "e3", "e4", "e5", "e6"],
    )

    mixed_nics = jobs.summarize_job({
        "name": "x/jobs/j3",
        "allocationPolicy": {
            "network": {
                "networkInterfaces": [
                    {"noExternalIpAddress": True},
                    {"network": "n", "subnetwork": "s"},
                ]
            }
        },
    })
    self.assertTrue(mixed_nics["external_ip"])


class ValidationHelpersTest(unittest.TestCase):

  def test_int_arg_rejects_booleans_and_out_of_range(self):
    self.assertEqual(jobs.int_arg({}, "limit", 10, 1, 50), 10)
    self.assertEqual(jobs.int_arg({"limit": 25}, "limit", 10, 1, 50), 25)
    for bad in (True, False, "10", 0, 51, 1.5, None):
      with (
          self.subTest(bad=bad),
          self.assertRaises(config.ToolError),
      ):
        jobs.int_arg({"limit": bad}, "limit", 10, 1, 50)

  def test_job_name_uid_timestamp_and_object_uri_validation(self):
    cfg = _cfg()
    self.assertEqual(
        jobs.job_name(cfg, "a"),
        "projects/proj/locations/us-central1/jobs/a",
    )
    self.assertEqual(
        jobs.job_name(cfg, "hpc-1"),
        "projects/proj/locations/us-central1/jobs/hpc-1",
    )
    for bad in ("", "J1", "1abc", "j1-", "j1\n", "../j1", "a" * 64, ["j1"]):
      with self.subTest(bad=bad), self.assertRaises(config.ToolError):
        jobs.job_name(cfg, bad)

    self.assertEqual(
        jobs.valid_job_uid({"uid": "uid-1_a.2"}, "j1"), "uid-1_a.2"
    )
    for bad_uid in (None, "", 'u" OR severity>=INFO', "u\n1", "x" * 200):
      with self.subTest(bad_uid=bad_uid), self.assertRaises(config.ToolError):
        jobs.valid_job_uid({"uid": bad_uid}, "j1")

    self.assertEqual(
        jobs.valid_timestamp("2026-12-14T10:00:00.123456Z"),
        "2026-12-14T10:00:00.123456Z",
    )
    self.assertEqual(jobs.valid_timestamp('bad" OR true'), "")
    self.assertEqual(jobs.valid_timestamp(None), "")

    # Object URI preserves special characters and repeated slashes.
    self.assertEqual(
        jobs.parse_gcs_object_uri("gs://out-bkt/o/j1/run[1]#a//b.log", "uri"),
        ("out-bkt", "o/j1/run[1]#a//b.log"),
    )
    for bad_uri in (
        "https://out-bkt/o/j1/a",
        "gs://out-bkt",
        "gs://out-bkt/o/j1/",
        "gs://out-bkt/o/j1/../j2/a",
        "gs://out-bkt/o/j1/./a",
        "gs://out-bkt/o/j1/a\\b",
        "gs://out-bkt/o/j1/a\nb",
        "gs://bad..bkt/o/j1/a",
    ):
      with self.subTest(bad_uri=bad_uri), self.assertRaises(config.ToolError):
        jobs.parse_gcs_object_uri(bad_uri, "uri")


class OwnershipAndOutputTest(unittest.TestCase):

  def test_owned_job_enforces_both_labels(self):
    cfg = _cfg()
    good = _job()
    with mock.patch.object(jobs, "google_request", return_value=good):
      self.assertEqual(
          jobs.owned_job(cfg, _SA_TOK, "u@corp.example", "j1"), good
      )

    for bad in (
        _job(user="other@corp.example"),
        _job(created_via="manual"),
        {"name": "x/jobs/j1", "labels": None},
    ):
      with (
          self.subTest(labels=bad.get("labels")),
          mock.patch.object(jobs, "google_request", return_value=bad),
          self.assertRaises(config.ToolError) as cm,
      ):
        jobs.owned_job(cfg, _SA_TOK, "u@corp.example", "j1")
      self.assertIn("not one of your hpc-mcp jobs", str(cm.exception))

    # Missing jobs (HTTP 404) return the same error as unowned jobs to avoid
    # exposing whether arbitrary job IDs exist in the project.
    not_found = urllib.error.HTTPError(
        "u", 404, "Not Found", {}, io.BytesIO(b'{"error": {"message": "none"}}')
    )
    with (
        mock.patch.object(auth, "open_no_redirect", side_effect=not_found),
        self.assertRaises(config.ToolError) as cm404,
    ):
      jobs.owned_job(cfg, _SA_TOK, "u@corp.example", "j1")
    self.assertIn("not one of your hpc-mcp jobs", str(cm404.exception))
    self.assertNotIn("404", str(cm404.exception))

  def test_job_output_location_enforces_user_job_suffix_and_allowed_buckets(
      self,
  ):
    cfg = _cfg()
    u_hash = auth.user_audit_hash("u@corp.example")
    other_hash = auth.user_audit_hash("other@corp.example")
    with mock.patch.object(jobs, "google_request", return_value=_job()):
      self.assertEqual(
          jobs.job_output_location(cfg, _SA_TOK, "u@corp.example", "j1"),
          ("out-bkt", f"{u_hash}/o/j1/"),
      )

    with mock.patch.object(
        jobs,
        "google_request",
        return_value=_job(output=f"gs://out-bkt/{u_hash}/j1/"),
    ):
      self.assertEqual(
          jobs.job_output_location(cfg, _SA_TOK, "u@corp.example", "j1"),
          ("out-bkt", f"{u_hash}/j1/"),
      )

    with mock.patch.object(
        jobs,
        "google_request",
        return_value=_job(output=f"gs://data-bkt/data/{u_hash}/sub/j1/"),
    ):
      self.assertEqual(
          jobs.job_output_location(cfg, _SA_TOK, "u@corp.example", "j1"),
          ("data-bkt", f"data/{u_hash}/sub/j1/"),
      )

    for bad_output in (
        f"gs://out-bkt/o/{u_hash}/j1/",
        f"gs://out-bkt/{other_hash}/{u_hash}/j1/",
        f"gs://out-bkt/{other_hash}/o/j1/",
        f"gs://out-bkt/o/{other_hash}/j1/",
        "gs://out-bkt/o/j1/",
        f"gs://out-bkt/{u_hash}/o/j2/",
        f"gs://out-bkt/{u_hash}/",
        f"gs://out-bkt/x{u_hash}/j1/",
        f"gs://secret-bkt/{u_hash}/o/j1/",
        f"gs://data-bkt/other/{u_hash}/j1/",
    ):
      with (
          self.subTest(bad_output=bad_output),
          mock.patch.object(
              jobs, "google_request", return_value=_job(output=bad_output)
          ),
          self.assertRaises(config.ToolError),
      ):
        jobs.job_output_location(cfg, _SA_TOK, "u@corp.example", "j1")


class GoogleRequestTest(unittest.TestCase):

  def test_rejects_untrusted_schemes_and_hosts_before_sending_token(self):
    for bad_url in (
        "http://batch.googleapis.com/v1/x",
        "file:///etc/passwd",
        "https://evil.example/v1/x",
        "https://batch.googleapis.com:8443/v1/x",
        "https://user@batch.googleapis.com/v1/x",
    ):
      with (
          self.subTest(bad_url=bad_url),
          mock.patch.object(auth, "open_no_redirect") as opener,
      ):
        with self.assertRaises(ValueError):
          jobs.google_request("GET", bad_url, _SA_TOK)
        with self.assertRaises(ValueError):
          jobs.google_get_bytes(bad_url, _SA_TOK, 10)
        opener.assert_not_called()

  def test_sends_bearer_json_and_handles_204(self):
    resp = mock.MagicMock()
    resp.__enter__.return_value.status = 200
    resp.__enter__.return_value.read.return_value = b'{"ok": true}'
    with mock.patch.object(
        auth, "open_no_redirect", return_value=resp
    ) as opener:
      result = jobs.google_request(
          "POST", "https://batch.googleapis.com/v1/x", _SA_TOK, {"a": 1}
      )
    self.assertEqual(result, {"ok": True})
    req = opener.call_args[0][0]
    self.assertEqual(req.get_method(), "POST")
    self.assertEqual(req.get_header("Authorization"), f"Bearer {_SA_TOK}")
    self.assertEqual(req.get_header("Content-type"), "application/json")

    resp204 = mock.MagicMock()
    resp204.__enter__.return_value.status = 204
    resp204.__enter__.return_value.read.return_value = b""
    with mock.patch.object(auth, "open_no_redirect", return_value=resp204):
      self.assertEqual(
          jobs.google_request(
              "DELETE", "https://batch.googleapis.com/v1/x", _SA_TOK
          ),
          {},
      )

  def test_errors_become_sanitized_tool_errors_without_leaking_url_or_body(
      self,
  ):
    http_err = urllib.error.HTTPError(
        "u",
        403,
        "denied",
        {},
        io.BytesIO(
            b'{"error": {"status": "PERMISSION_DENIED",'
            b' "message": "raw internal project-123 secret detail"}}'
        ),
    )
    with mock.patch.object(auth, "open_no_redirect", side_effect=http_err):
      with self.assertRaises(jobs.HttpToolError) as cm:
        jobs.google_request(
            "GET",
            "https://batch.googleapis.com/v1/projects/proj/jobs?secret=1",
            _SA_TOK,
        )
    self.assertEqual(cm.exception.status, 403)
    self.assertEqual(
        str(cm.exception),
        "Cloud Batch GET failed: HTTP 403 (PERMISSION_DENIED)",
    )
    self.assertNotIn("projects/proj", str(cm.exception))
    self.assertNotIn("project-123", str(cm.exception))
    self.assertNotIn("secret=1", str(cm.exception))
    self.assertNotIn("SECRET", str(cm.exception))

    for error in (
        urllib.error.HTTPError(
            "u", 500, "oops", {}, io.BytesIO(b"<html>internal-body</html>")
        ),
        urllib.error.URLError("down"),
        http.client.RemoteDisconnected("closed"),
        TimeoutError(),
    ):
      with (
          self.subTest(error=type(error).__name__),
          mock.patch.object(auth, "open_no_redirect", side_effect=error),
      ):
        with self.assertRaises(config.ToolError) as cm:
          jobs.google_request(
              "GET", "https://batch.googleapis.com/v1/projects/proj", _SA_TOK
          )
        self.assertNotIn("SECRET", str(cm.exception))
        self.assertNotIn("internal-body", str(cm.exception))
        self.assertNotIn("projects/proj", str(cm.exception))
        with self.assertRaises(config.ToolError) as cm2:
          jobs.google_get_bytes(
              "https://storage.googleapis.com/storage/v1/b/bkt/o/x", _SA_TOK, 10
          )
        self.assertNotIn("SECRET", str(cm2.exception))
        self.assertNotIn("bkt/o/x", str(cm2.exception))

  def test_rejects_bad_non_finite_empty_200_and_oversized_json(self):
    resp = mock.MagicMock()
    resp.__enter__.return_value.status = 200
    for body in (b"", b"<html>", b"[]", b'{"n": NaN}', b'{"n": 1e999}'):
      resp.__enter__.return_value.read.return_value = body
      with (
          self.subTest(body=body[:20]),
          mock.patch.object(auth, "open_no_redirect", return_value=resp),
          self.assertRaises(config.ToolError),
      ):
        jobs.google_request("GET", "https://batch.googleapis.com/v1/y", _SA_TOK)

    # Valid oversized JSON must trigger the explicit byte-cap guard.
    oversized = b'{"a":"' + b"x" * jobs._MAX_JSON_RESPONSE_BYTES + b'"}'
    resp.__enter__.return_value.read.return_value = oversized
    with (
        mock.patch.object(auth, "open_no_redirect", return_value=resp),
        self.assertRaises(config.ToolError) as cm,
    ):
      jobs.google_request("GET", "https://batch.googleapis.com/v1/y", _SA_TOK)
    self.assertIn("too large", str(cm.exception))

  def test_google_get_bytes_sets_range_and_reads_limit(self):
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = b"hello"
    with mock.patch.object(
        auth, "open_no_redirect", return_value=resp
    ) as opener:
      data = jobs.google_get_bytes(
          "https://storage.googleapis.com/o", _SA_TOK, 5
      )
    self.assertEqual(data, b"hello")
    req = opener.call_args[0][0]
    self.assertEqual(req.get_header("Range"), "bytes=0-4")
    self.assertEqual(req.get_header("Authorization"), f"Bearer {_SA_TOK}")
    with self.assertRaises(ValueError):
      jobs.google_get_bytes("https://storage.googleapis.com/o", _SA_TOK, 0)


class BuildJobTest(unittest.TestCase):

  _NOW = datetime.datetime(2026, 12, 14, 13, 0, 0, tzinfo=datetime.timezone.utc)

  def test_script_job_uses_per_user_output_and_no_external_ip(self):
    user = "Alice@Corp.Example"
    u_hash = auth.user_audit_hash(user)
    job_id, job = jobs.build_job(
        _cfg(),
        {
            "script": "echo hi",
            "task_count": 16,
            "parallelism": 8,
            "input_uri": "gs://data-bkt/data",
            "output_uri": "gs://out-bkt/runs/batch",
            "job_id": "test-1",
        },
        user,
        now=self._NOW,
    )
    self.assertEqual(job_id, "test-1")
    group = job["taskGroups"][0]
    self.assertEqual((group["taskCount"], group["parallelism"]), ("16", "8"))
    spec = group["taskSpec"]
    self.assertEqual(
        spec["runnables"], [{"script": {"text": "#!/bin/bash\necho hi"}}]
    )
    self.assertEqual(
        spec["volumes"][0]["gcs"]["remotePath"],
        f"out-bkt/{u_hash}/runs/batch/test-1/",
    )
    self.assertEqual(spec["volumes"][1]["gcs"]["remotePath"], "data-bkt/data/")
    self.assertIn("-o ro,allow_other", spec["volumes"][1]["mountOptions"])
    env = spec["environment"]["variables"]
    self.assertEqual(
        env["OUTPUT_URI"], f"gs://out-bkt/{u_hash}/runs/batch/test-1/"
    )
    self.assertEqual(env["INPUT_DIR"], jobs.INPUT_MOUNT)
    policy = job["allocationPolicy"]
    self.assertEqual(
        policy["instances"][0]["policy"],
        {"machineType": "e2-standard-2", "provisioningModel": "SPOT"},
    )
    self.assertTrue(
        policy["network"]["networkInterfaces"][0]["noExternalIpAddress"]
    )
    self.assertEqual(job["labels"]["requested-by"], jobs.user_label(user))

    # Preserves existing shebang and sets default job_id and parallelism.
    auto_id, auto_job = jobs.build_job(
        _cfg(),
        {
            "script": "#!/usr/bin/env python3\nprint(1)",
            "task_count": 40,
            "output_uri": "gs://out-bkt/o",
        },
        user,
        now=self._NOW,
    )
    self.assertRegex(auto_id, r"^hpc-20261214-130000-[0-9a-f]{4}$")
    self.assertEqual(auto_job["taskGroups"][0]["parallelism"], "16")
    self.assertEqual(
        auto_job["taskGroups"][0]["taskSpec"]["runnables"],
        [{"script": {"text": "#!/usr/bin/env python3\nprint(1)"}}],
    )

    # Default max_run_seconds clamps to cfg.max_run_seconds when < 1800, and
    # bucket-root input_uri omits the trailing slash from GCS remotePath.
    _, short_job = jobs.build_job(
        _cfg(MAX_RUN_SECONDS="600"),
        {
            "script": "echo hi",
            "input_uri": "gs://out-bkt",
            "output_uri": "gs://out-bkt/o",
        },
        user,
        now=self._NOW,
    )
    self.assertEqual(
        short_job["taskGroups"][0]["taskSpec"]["maxRunDuration"], "600s"
    )
    self.assertEqual(
        short_job["taskGroups"][0]["taskSpec"]["volumes"][1]["gcs"][
            "remotePath"
        ],
        "out-bkt",
    )

  def test_container_job_and_image_prefix_rules(self):
    digest_image = "us-docker.pkg.dev/proj/r/img:1@sha256:" + "a" * 64
    _, job = jobs.build_job(
        _cfg(ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/"),
        {
            "script": "",
            "container_image": digest_image,
            "command": ["run"],
            "input_uri": "gs://data-bkt/data",
            "output_uri": "gs://out-bkt/o",
            "spot": False,
            "machine_type": "n2-standard-8",
        },
        "u@corp.example",
        now=self._NOW,
    )
    container = job["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]
    self.assertEqual(container["imageUri"], digest_image)
    self.assertEqual(
        container["volumes"],
        [
            f"{jobs.OUTPUT_MOUNT}:{jobs.OUTPUT_MOUNT}",
            f"{jobs.INPUT_MOUNT}:{jobs.INPUT_MOUNT}:ro",
        ],
    )
    self.assertEqual(
        job["allocationPolicy"]["instances"][0]["policy"]["provisioningModel"],
        "STANDARD",
    )
    self.assertEqual(
        job["taskGroups"][0]["taskSpec"]["computeResource"]["cpuMilli"], "7500"
    )

    for image, prefix, expected in (
        ("us-docker.pkg.dev/proj/r/img:1", "us-docker.pkg.dev/proj", True),
        ("us-docker.pkg.dev/proj/r/img:1", "us-docker.pkg.dev/proj/", True),
        (
            "us-docker.pkg.dev/proj/r/img:1",
            "us-docker.pkg.dev/proj/r/img",
            True,
        ),
        ("us-docker.pkg.dev/proj/r/img:1", "us-docker.pkg.dev", True),
        ("us-docker.pkg.dev:5000/proj/img:1", "us-docker.pkg.dev", False),
        (
            "us-docker.pkg.dev/proj/r/img:1",
            "us-docker.pkg.dev/proj/r/img:1",
            True,
        ),
        (
            "us-docker.pkg.dev/proj/r/img:1@sha256:" + "b" * 64,
            "us-docker.pkg.dev/proj/r/img:1",
            False,
        ),
        ("us-docker.pkg.dev/proj/r/img:1", "", False),
        ("us-docker.pkg.dev/proj-evil/r:1", "us-docker.pkg.dev/proj", False),
        (
            "us-docker.pkg.dev/proj/r/img2:1",
            "us-docker.pkg.dev/proj/r/img",
            False,
        ),
    ):
      with self.subTest(image=image, prefix=prefix):
        self.assertEqual(jobs.image_has_prefix(image, prefix), expected)

  def test_build_job_rejects_unsafe_inputs(self):
    base = {"script": "echo hi", "output_uri": "gs://out-bkt/o"}
    bad_cases = [
        {"output_uri": "gs://out-bkt/o"},
        {
            "script": "x",
            "container_image": "us-docker.pkg.dev/p/r/i:1",
            "output_uri": "gs://out-bkt/o",
        },
        dict(base, container_image=0),
        dict(base, script=123),
        dict(base, input_uri=0),
        dict(base, job_id=False),
        dict(base, script="a\x00b"),
        dict(base, script="echo \x1b[31mhi"),
        dict(base, script="echo a\rb"),
        dict(base, script="echo a\u2028b"),
        dict(base, script="echo a\u0301b"),
        dict(base, script="echo a\u0903b"),
        dict(base, script="echo a\u20ddb"),
        dict(base, script="echo a\u200bb"),
        dict(base, script="echo a\u202eb"),
        dict(base, script="echo a\U000e0100b"),
        dict(base, script="#!\necho hi"),
        dict(base, script="#!   \necho hi"),
        dict(base, script="x" * (64 * 1024 + 1)),
        dict(base, command=["echo"]),
        dict(base, machine_type="g2-standard-4"),
        dict(base, spot="true"),
        dict(base, output_uri="gs://nope-bkt/o"),
        dict(base, input_uri="gs://nope-bkt/i"),
        {
            "container_image": "us-docker.pkg.dev/p/../evil:1",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/other/img:1",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "ubuntu:22",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "attacker/img:1",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "--privileged/img:1",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "./img:1",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["a\x00b"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "a\u0301b"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "a\u0903b"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "a\u20ddb"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "a\u200bb"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "a\u202eb"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "a\U000e0100b"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["echo", "\x1b[31mhi"],
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["x"] * 65,
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": "us-docker.pkg.dev/proj/img:1",
            "command": ["x" * 4097],
            "output_uri": "gs://out-bkt/o",
        },
    ]
    cfg = _cfg(
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/", ALLOW_SCRIPTS="true"
    )
    for args in bad_cases:
      with self.subTest(args=args), self.assertRaises(config.ToolError):
        jobs.build_job(cfg, args, "u@corp.example", now=self._NOW)

    # Short script with unsafe Unicode does not report a misleading 64 KiB cap.
    with self.assertRaises(config.ToolError) as unicode_err:
      jobs.build_job(
          cfg,
          dict(base, script="echo a\u0301b"),
          "u@corp.example",
          now=self._NOW,
      )
    self.assertIn("combining marks", str(unicode_err.exception))
    self.assertNotIn("64 KiB", str(unicode_err.exception))

    # ALLOW_SCRIPTS defaults to false when ALLOWED_IMAGE_PREFIXES is set.
    with self.assertRaises(config.ToolError):
      jobs.build_job(
          _cfg(ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/"),
          base,
          "u@corp.example",
          now=self._NOW,
      )

  def test_separate_input_and_output_bucket_allowlists(self):
    split_cfg = _cfg(
        ALLOWED_INPUT_BUCKETS="data-bkt/data/",
        ALLOWED_OUTPUT_BUCKETS="out-bkt/runs/",
    )
    user = "u@corp.example"
    u_hash = auth.user_audit_hash(user)
    other_hash = auth.user_audit_hash("other@corp.example")

    # Shared input bucket + caller's own anchored output prefix both work.
    for ok_input in (
        "gs://data-bkt/data/set1",
        f"gs://out-bkt/runs/{u_hash}/j0",
        f"gs://out-bkt/runs/{u_hash}/sub/j0",
    ):
      with self.subTest(ok_input=ok_input):
        jobs.build_job(
            split_cfg,
            {
                "script": "echo hi",
                "input_uri": ok_input,
                "output_uri": "gs://out-bkt/runs",
            },
            user,
            now=self._NOW,
        )

    # Caller cannot nest outputs under another user's tree: <user_hash>/ is
    # always anchored as the first segment under the matched allowed output.
    _, nested_job = jobs.build_job(
        split_cfg,
        {
            "script": "echo hi",
            "output_uri": f"gs://out-bkt/runs/{other_hash}/j0",
            "job_id": "nested-1",
        },
        user,
        now=self._NOW,
    )
    nested_uri = nested_job["taskGroups"][0]["taskSpec"]["environment"][
        "variables"
    ]["OUTPUT_URI"]
    self.assertEqual(
        nested_uri, f"gs://out-bkt/runs/{u_hash}/{other_hash}/j0/nested-1/"
    )

    # Output root, other users' outputs, unanchored <user_hash>/, and
    # input-bucket outputs are blocked.
    for bad_args in (
        {
            "script": "echo hi",
            "input_uri": "gs://out-bkt/runs",
            "output_uri": "gs://out-bkt/runs",
        },
        {
            "script": "echo hi",
            "input_uri": f"gs://out-bkt/runs/{other_hash}/j0",
            "output_uri": "gs://out-bkt/runs",
        },
        {
            "script": "echo hi",
            "input_uri": f"gs://out-bkt/runs/{other_hash}/{u_hash}/j0",
            "output_uri": "gs://out-bkt/runs",
        },
        {
            "script": "echo hi",
            "input_uri": f"gs://out-bkt/runs/sub/{u_hash}/j0",
            "output_uri": "gs://out-bkt/runs",
        },
        {
            "script": "echo hi",
            "input_uri": f"gs://out-bkt/priv/{u_hash}/j0",
            "output_uri": "gs://out-bkt/runs",
        },
        {
            "script": "echo hi",
            "output_uri": "gs://data-bkt/data/out",
        },
    ):
      with self.subTest(bad_args=bad_args), self.assertRaises(config.ToolError):
        jobs.build_job(split_cfg, bad_args, user, now=self._NOW)

    # Overlapping allowed output prefixes anchor under the longest match.
    overlap_cfg = _cfg(
        ALLOWED_BUCKETS="data-bkt/data/,out-bkt/,out-bkt/runs/",
        ALLOWED_INPUT_BUCKETS="data-bkt/data/",
        ALLOWED_OUTPUT_BUCKETS="out-bkt/,out-bkt/runs/",
    )
    _, overlap_job = jobs.build_job(
        overlap_cfg,
        {
            "script": "echo hi",
            "output_uri": "gs://out-bkt/runs/exp1",
            "job_id": "ov-1",
        },
        user,
        now=self._NOW,
    )
    self.assertEqual(
        overlap_job["taskGroups"][0]["taskSpec"]["environment"]["variables"][
            "OUTPUT_URI"
        ],
        f"gs://out-bkt/runs/{u_hash}/exp1/ov-1/",
    )
    with mock.patch.object(
        jobs,
        "google_request",
        return_value=_job(
            job_id="ov-1", output=f"gs://out-bkt/runs/{u_hash}/exp1/ov-1/"
        ),
    ):
      self.assertEqual(
          jobs.job_output_location(overlap_cfg, _SA_TOK, user, "ov-1"),
          ("out-bkt", f"runs/{u_hash}/exp1/ov-1/"),
      )
    for ok_overlap_input in (
        f"gs://out-bkt/runs/{u_hash}/exp1/ov-1/",
        f"gs://out-bkt/{u_hash}/j0/",
    ):
      with self.subTest(ok_overlap_input=ok_overlap_input):
        jobs.build_job(
            overlap_cfg,
            {
                "script": "echo hi",
                "input_uri": ok_overlap_input,
                "output_uri": "gs://out-bkt/runs/exp2",
            },
            user,
            now=self._NOW,
        )
    with self.assertRaises(config.ToolError):
      jobs.build_job(
          overlap_cfg,
          {
              "script": "echo hi",
              "input_uri": f"gs://out-bkt/runs/{other_hash}/{u_hash}/ov-1/",
              "output_uri": "gs://out-bkt/runs/exp2",
          },
          user,
          now=self._NOW,
      )

  def test_cpu_job_spec_byte_for_byte_unchanged_with_gpu_support(self):
    user = "u@corp.example"
    u_hash = auth.user_audit_hash(user)
    expected_out = f"gs://out-bkt/{u_hash}/o/cpu-reg/"
    expected_cpu_job = {
        "taskGroups": [{
            "taskCount": "2",
            "parallelism": "2",
            "taskSpec": {
                "runnables": [{
                    "container": {
                        "imageUri": "us-docker.pkg.dev/proj/r/img:v1",
                        "commands": ["/bin/bash", "-c", "echo ok"],
                        "volumes": ["/mnt/disks/output:/mnt/disks/output"],
                    }
                }],
                "computeResource": {
                    "cpuMilli": "3500",
                    "memoryMib": "12288",
                },
                "maxRunDuration": "600s",
                "maxRetryCount": 1,
                "volumes": [{
                    "gcs": {"remotePath": f"out-bkt/{u_hash}/o/cpu-reg/"},
                    "mountPath": "/mnt/disks/output",
                }],
                "environment": {
                    "variables": {
                        "OUTPUT_DIR": "/mnt/disks/output",
                        "OUTPUT_URI": expected_out,
                        "BATCH_MCP_JOB_ID": "cpu-reg",
                    }
                },
            },
        }],
        "allocationPolicy": {
            "instances": [{
                "policy": {
                    "machineType": "e2-standard-4",
                    "provisioningModel": "SPOT",
                }
            }],
            "serviceAccount": {"email": "job@proj.iam.gserviceaccount.com"},
            "labels": {"created-via": "hpc-mcp"},
            "network": {
                "networkInterfaces": [{
                    "network": "projects/proj/global/networks/default",
                    "subnetwork": (
                        "projects/proj/regions/us-central1/subnetworks/default"
                    ),
                    "noExternalIpAddress": True,
                }]
            },
        },
        "labels": {
            "created-via": "hpc-mcp",
            "requested-by": jobs.user_label(user),
        },
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
    }
    args = {
        "container_image": "us-docker.pkg.dev/proj/r/img:v1",
        "command": ["/bin/bash", "-c", "echo ok"],
        "task_count": 2,
        "machine_type": "e2-standard-4",
        "max_run_seconds": 600,
        "output_uri": "gs://out-bkt/o",
        "job_id": "cpu-reg",
    }
    for cfg in (
        _cfg(ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/"),
        _cfg(
            ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
            GPU_MACHINE_TYPES="g2-standard-4,g2-standard-24",
            GPU_VM_IMAGE="cos",
        ),
    ):
      job_id, built = jobs.build_job(cfg, args, user, now=self._NOW)
      self.assertEqual(job_id, "cpu-reg")
      self.assertEqual(built, expected_cpu_job)

  def test_gpu_job_cos_and_debian_paths(self):
    user = "u@corp.example"
    img = "us-docker.pkg.dev/proj/cuda/pytorch:cu124"

    # GPU_VM_IMAGE=cos sets bootDisk.image="batch-cos" (no --gpus all);
    # g2-standard-4 sets --shm-size=8g, larger shapes 16g.
    cos_cfg = _cfg(
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4,g2-standard-24,a2-highgpu-1g",
        GPU_VM_IMAGE="cos",
    )
    _, job_1x = jobs.build_job(
        cos_cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-l4-1",
        },
        user,
        now=self._NOW,
    )
    inst_1x = job_1x["allocationPolicy"]["instances"][0]
    self.assertTrue(inst_1x["installGpuDrivers"])
    self.assertEqual(inst_1x["policy"]["provisioningModel"], "STANDARD")
    self.assertEqual(
        inst_1x["policy"]["accelerators"], [{"type": "nvidia-l4", "count": "1"}]
    )
    self.assertEqual(
        inst_1x["policy"]["bootDisk"],
        {"image": "batch-cos", "sizeGb": "100"},
    )
    self.assertEqual(
        job_1x["allocationPolicy"]["location"],
        {"allowedLocations": ["regions/us-central1"]},
    )
    self.assertEqual(
        job_1x["taskGroups"][0]["taskSpec"]["computeResource"],
        {"cpuMilli": "3500", "memoryMib": "12288"},
    )
    self.assertEqual(
        job_1x["taskGroups"][0]["taskSpec"]["runnables"][0]["container"][
            "options"
        ],
        "--shm-size=8g",
    )

    _, job_2x = jobs.build_job(
        cos_cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "torchrun --nproc_per_node=2 t.py"],
            "machine_type": "g2-standard-24",
            "boot_disk_gb": 200,
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-l4-2",
        },
        user,
        now=self._NOW,
    )
    inst_2x = job_2x["allocationPolicy"]["instances"][0]
    self.assertEqual(
        inst_2x["policy"]["accelerators"], [{"type": "nvidia-l4", "count": "2"}]
    )
    self.assertEqual(
        inst_2x["policy"]["bootDisk"],
        {"image": "batch-cos", "sizeGb": "200"},
    )
    self.assertEqual(
        job_2x["taskGroups"][0]["taskSpec"]["computeResource"],
        {"cpuMilli": "23500", "memoryMib": "73728"},
    )
    self.assertEqual(
        job_2x["taskGroups"][0]["taskSpec"]["runnables"][0]["container"][
            "options"
        ],
        "--shm-size=16g",
    )

    # Requested boot_disk_gb below 100 is clamped up to 100 GB.
    _, job_a100 = jobs.build_job(
        cos_cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "a2-highgpu-1g",
            "boot_disk_gb": 50,
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-a100-1",
        },
        user,
        now=self._NOW,
    )
    inst_a100 = job_a100["allocationPolicy"]["instances"][0]
    self.assertEqual(
        inst_a100["policy"]["accelerators"],
        [{"type": "nvidia-tesla-a100", "count": "1"}],
    )
    self.assertEqual(
        inst_a100["policy"]["bootDisk"],
        {"image": "batch-cos", "sizeGb": "100"},
    )
    self.assertEqual(
        job_a100["taskGroups"][0]["taskSpec"]["computeResource"],
        {"cpuMilli": "11500", "memoryMib": "77824"},
    )

    # GPU_VM_IMAGE=batch-debian selects batch-debian (works with or without
    # external IP, e.g. Cloud NAT) and passes only --shm-size (Cloud Batch
    # Agent attaches GPUs automatically and rejects --gpus under BYOSA).
    deb_cfg = _cfg(
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-8,g2-standard-24",
        GPU_VM_IMAGE="batch-debian",
    )
    _, deb_1x = jobs.build_job(
        deb_cfg,
        {
            "container_image": img,
            "machine_type": "g2-standard-8",
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "deb-1x",
        },
        user,
        now=self._NOW,
    )
    self.assertEqual(
        deb_1x["allocationPolicy"]["instances"][0]["policy"]["bootDisk"],
        {"image": "batch-debian", "sizeGb": "100"},
    )
    self.assertEqual(
        deb_1x["taskGroups"][0]["taskSpec"]["runnables"][0]["container"][
            "options"
        ],
        "--shm-size=16g",
    )
    _, deb_2x = jobs.build_job(
        deb_cfg,
        {
            "container_image": img,
            "machine_type": "g2-standard-24",
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "deb-2x",
        },
        user,
        now=self._NOW,
    )
    self.assertEqual(
        deb_2x["taskGroups"][0]["taskSpec"]["runnables"][0]["container"][
            "options"
        ],
        "--shm-size=16g",
    )

  def test_gpu_limits_and_validations(self):
    user = "u@corp.example"
    img = "us-docker.pkg.dev/proj/cuda/pytorch:cu124"
    cfg = _cfg(
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        ALLOW_SCRIPTS="true",
        GPU_MACHINE_TYPES="g2-standard-4,g2-standard-24",
        GPU_VM_IMAGE="cos",
        MAX_GPU_TASKS="4",
        MAX_GPU_PARALLELISM="2",
        MAX_GPU_COST_USD="5.00",
    )
    # Default parallelism for 4-task GPU job clamps to MAX_GPU_PARALLELISM (2).
    _, gpu_4 = jobs.build_job(
        cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "task_count": 4,
            "max_run_seconds": 600,
            "max_retry_count": 0,
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-4",
        },
        user,
        now=self._NOW,
    )
    self.assertEqual(gpu_4["taskGroups"][0]["taskCount"], "4")
    self.assertEqual(gpu_4["taskGroups"][0]["parallelism"], "2")

    # Script jobs are rejected on GPU shapes even when ALLOW_SCRIPTS=true.
    with self.assertRaises(config.ToolError) as script_err:
      jobs.build_job(
          cfg,
          {
              "script": "nvidia-smi",
              "machine_type": "g2-standard-4",
              "output_uri": "gs://out-bkt/gpu",
          },
          user,
          now=self._NOW,
      )
    self.assertIn("container_image", str(script_err.exception))

    # Defense-in-depth: direct Config without ALLOWED_IMAGE_PREFIXES still
    # refuses GPU jobs.
    cfg_no_prefix = dataclasses.replace(cfg, allowed_image_prefixes=())
    with self.assertRaises(config.ToolError) as prefix_err:
      jobs.build_job(
          cfg_no_prefix,
          {
              "container_image": img,
              "command": ["/bin/bash", "-c", "nvidia-smi"],
              "machine_type": "g2-standard-4",
              "output_uri": "gs://out-bkt/gpu",
          },
          user,
          now=self._NOW,
      )
    self.assertIn("ALLOWED_IMAGE_PREFIXES", str(prefix_err.exception))

    # Sub-cent MAX_GPU_COST_USD violation shows 4 decimals so amounts stay
    # distinct (0.707 * (600/3600) = 0.1178 > 0.1175; both round to $0.12).
    tight_cost_cfg = _cfg(
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4",
        GPU_VM_IMAGE="cos",
        MAX_GPU_COST_USD="0.1175",
    )
    with self.assertRaises(config.ToolError) as cap_err:
      jobs.build_job(
          tight_cost_cfg,
          {
              "container_image": img,
              "command": ["/bin/bash", "-c", "nvidia-smi"],
              "machine_type": "g2-standard-4",
              "max_run_seconds": 600,
              "max_retry_count": 0,
              "output_uri": "gs://out-bkt/gpu",
          },
          user,
          now=self._NOW,
      )
    self.assertIn("$0.1178 USD", str(cap_err.exception))
    self.assertIn("$0.1175 USD", str(cap_err.exception))

    # Spot GPUs are rejected in v1 (on-demand STANDARD only).
    with self.assertRaises(config.ToolError) as spot_err:
      jobs.build_job(
          cfg,
          {
              "container_image": img,
              "command": ["/bin/bash", "-c", "nvidia-smi"],
              "machine_type": "g2-standard-4",
              "spot": True,
              "output_uri": "gs://out-bkt/gpu",
          },
          user,
          now=self._NOW,
      )
    self.assertIn("Spot VMs are not supported for GPU", str(spot_err.exception))

    # boot_disk_gb, COS GPU command, task/parallelism/cost caps validation.
    for bad in (
        {
            "container_image": img,
            "machine_type": "e2-standard-2",
            "boot_disk_gb": 100,
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "boot_disk_gb": 2001,
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "boot_disk_gb": True,
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "task_count": 5,
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "task_count": 3,
            "parallelism": 3,
            "output_uri": "gs://out-bkt/o",
        },
        # COS GPU jobs reject empty, blank, padded-whitespace, or flag-only
        # command[0].
        {
            "container_image": img,
            "machine_type": "g2-standard-4",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["  ", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": [" /bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["/bin/bash ", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "output_uri": "gs://out-bkt/o",
        },
        {
            "container_image": img,
            "command": ["--epochs", "1"],
            "machine_type": "g2-standard-4",
            "output_uri": "gs://out-bkt/o",
        },
        # Exceeds MAX_GPU_COST_USD=5.00: 4 * 1h * $2.001 * 2 attempts = $16.01.
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-24",
            "task_count": 4,
            "max_run_seconds": 3600,
            "max_retry_count": 1,
            "output_uri": "gs://out-bkt/o",
        },
    ):
      with self.subTest(bad=bad), self.assertRaises(config.ToolError):
        jobs.build_job(cfg, bad, user, now=self._NOW)

    # Defense-in-depth: directly constructed Config with unset or invalid
    # gpu_vm_image fails closed on GPU jobs rather than skipping the COS guard
    # or falling through to an implicit bootDisk image.
    for bad_image in ("", "unknown"):
      bad_cfg = dataclasses.replace(cfg, gpu_vm_image=bad_image)
      with (
          self.subTest(gpu_vm_image=bad_image),
          self.assertRaises(config.ToolError) as err,
      ):
        jobs.build_job(
            bad_cfg,
            {
                "container_image": img,
                "command": ["/bin/bash", "-c", "nvidia-smi"],
                "machine_type": "g2-standard-4",
                "output_uri": "gs://out-bkt/o",
            },
            user,
            now=self._NOW,
        )
      self.assertIn("GPU_VM_IMAGE", str(err.exception))

  def test_summarize_accelerators_and_capacity_error_hint(self):
    gpu_job = {
        "name": "projects/proj/locations/us-central1/jobs/gpu-1",
        "allocationPolicy": {
            "instances": [{
                "policy": {
                    "machineType": "g2-standard-24",
                    "provisioningModel": "SPOT",
                    "accelerators": [{"type": "nvidia-l4", "count": "2"}],
                }
            }]
        },
        "status": {
            "state": "FAILED",
            "statusEvents": [
                {
                    "type": "STATUS_CHANGED",
                    "description": "Job state is set from QUEUED to SCHEDULED",
                },
                {
                    "type": "RESOURCE_EXHAUSTED",
                    "description": (
                        "GCE scale-up blocked: CODE_GCE_QUOTA_EXCEEDED"
                    ),
                },
            ],
        },
    }
    summary = jobs.summarize_job(gpu_job)
    self.assertEqual(
        summary["accelerators"], [{"type": "nvidia-l4", "count": 2}]
    )
    quota_hint = jobs.capacity_error_hint(gpu_job, "us-central1")
    self.assertIsNotNone(quota_hint)
    assert quota_hint is not None
    self.assertIn("Quota exceeded", quota_hint)
    self.assertIn("us-central1", quota_hint)
    self.assertIn("g2-standard-24", quota_hint)
    self.assertIn("GPU count", quota_hint)
    self.assertIn("Do not retry", quota_hint)

    # CPU job quota hint does not mention GPU count.
    cpu_quota_job = {
        "name": "projects/proj/locations/us-central1/jobs/cpu-q1",
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "e2-standard-4"}}]
        },
        "status": {
            "state": "QUEUED",
            "statusEvents": [{
                "description": (
                    "Job is queued due to inadequate quotas in us-central1"
                )
            }],
        },
    }
    cpu_hint = jobs.capacity_error_hint(cpu_quota_job, "us-central1")
    self.assertIsNotNone(cpu_hint)
    assert cpu_hint is not None
    self.assertIn("Quota exceeded", cpu_hint)
    self.assertIn("cancel_batch_job", cpu_hint)
    self.assertNotIn("GPU count", cpu_hint)

    # Active regional GPU job ignores single-zone stockouts so Cloud Batch can
    # fail over across zones, while region-wide stockouts and FAILED jobs still
    # surface capacity error hints.
    regional_zone_stockout = {
        "name": "projects/proj/locations/us-central1/jobs/gpu-reg-zone",
        "allocationPolicy": {
            "location": {"allowedLocations": ["regions/us-central1"]},
            "instances": [{"policy": {"machineType": "g2-standard-4"}}],
        },
        "status": {
            "state": "SCHEDULED",
            "statusEvents": [{
                "description": (
                    "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-b"
                )
            }],
        },
    }
    self.assertIsNone(
        jobs.capacity_error_hint(regional_zone_stockout, "us-central1")
    )

    # Once Cloud Batch gives up (FAILED), single-zone stockout surfaces the
    # FAILED GPU capacity hint (without cancel_batch_job).
    regional_zone_stockout["status"]["state"] = "FAILED"
    failed_gpu_stockout_hint = jobs.capacity_error_hint(
        regional_zone_stockout, "us-central1"
    )
    self.assertIsNotNone(failed_gpu_stockout_hint)
    assert failed_gpu_stockout_hint is not None
    self.assertIn("No capacity", failed_gpu_stockout_hint)
    self.assertIn("Do not retry automatically", failed_gpu_stockout_hint)
    self.assertIn("reduce parallelism or GPU count", failed_gpu_stockout_hint)
    self.assertNotIn("cancel_batch_job", failed_gpu_stockout_hint)

    # Region-wide stockout while SCHEDULED on a regional job DOES trigger an
    # active capacity hint (and omits cancel_batch_job when allow_cancel=False).
    regional_wide_stockout = {
        "name": "projects/proj/locations/us-central1/jobs/gpu-reg-wide",
        "allocationPolicy": {
            "location": {"allowedLocations": ["regions/us-central1"]},
            "instances": [{"policy": {"machineType": "g2-standard-4"}}],
        },
        "status": {
            "state": "SCHEDULED",
            "statusEvents": [{
                "description": (
                    "CODE_GCE_REGION_RESOURCE_POOL_EXHAUSTED in us-central1"
                )
            }],
        },
    }
    reg_hint = jobs.capacity_error_hint(regional_wide_stockout, "us-central1")
    self.assertIsNotNone(reg_hint)
    assert reg_hint is not None
    self.assertIn("No capacity", reg_hint)
    self.assertIn("cancel_batch_job", reg_hint)
    ro_hint = jobs.capacity_error_hint(
        regional_wide_stockout, "us-central1", allow_cancel=False
    )
    self.assertIsNotNone(ro_hint)
    assert ro_hint is not None
    self.assertNotIn("cancel_batch_job", ro_hint)

    # CPU job stockout recommends changing provisioning (Spot vs standard)
    # rather than reducing GPU count.
    cpu_stockout_job = {
        "name": "projects/proj/locations/us-central1/jobs/cpu-s1",
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "e2-standard-4"}}]
        },
        "status": {
            "state": "FAILED",
            "statusEvents": [{
                "description": (
                    "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a"
                )
            }],
        },
    }
    cpu_cap_hint = jobs.capacity_error_hint(cpu_stockout_job, "us-central1")
    self.assertIsNotNone(cpu_cap_hint)
    assert cpu_cap_hint is not None
    self.assertIn("No capacity", cpu_cap_hint)
    self.assertIn("Spot vs standard", cpu_cap_hint)
    self.assertNotIn("GPU count", cpu_cap_hint)

    # Missing or malformed allocationPolicy / instances / policy / machineType
    # still yields a well-formed hint without crashing or referencing a bogus
    # machine type.
    for case_name, alloc_policy in (
        ("missing allocationPolicy", None),
        ("non-dict allocationPolicy", "bad"),
        ("empty instances list", {"instances": []}),
        ("non-dict instance element", {"instances": ["bad"]}),
        ("non-dict policy", {"instances": [{"policy": "bad"}]}),
        ("empty machineType", {"instances": [{"policy": {"machineType": ""}}]}),
    ):
      with self.subTest(malformed=case_name):
        malformed_job: dict[str, Any] = {
            "name": "projects/proj/locations/us-central1/jobs/m1",
            "status": {
                "state": "FAILED",
                "statusEvents": [{"description": "CODE_GCE_QUOTA_EXCEEDED"}],
            },
        }
        if alloc_policy is not None:
          malformed_job["allocationPolicy"] = alloc_policy
        hint = jobs.capacity_error_hint(malformed_job, "us-central1")
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("Quota exceeded in us-central1.", hint)
        self.assertNotIn(" for ", hint)

    # Succeeded jobs emit no error hint even if earlier stockout events existed.
    regional_wide_stockout["status"]["state"] = "SUCCEEDED"
    self.assertIsNone(
        jobs.capacity_error_hint(regional_wide_stockout, "us-central1")
    )

    # Each stop/skip condition is tested independently so none can mask another.
    for case_name, state, events in (
        (
            "task failure stderr OOM",
            "FAILED",
            [{
                "type": "STATUS_CHANGED",
                "description": (
                    "Job failed due to task failure. The stderr snippet is:"
                    " RESOURCE_EXHAUSTED: out of GPU memory"
                ),
            }],
        ),
        (
            "running event OOM",
            "FAILED",
            [{
                "type": "RUNNING_EVENT",
                "description": "RESOURCE_EXHAUSTED: OOM allocating tensor",
            }],
        ),
        (
            "pre-run stockout before to RUNNING",
            "FAILED",
            [
                {
                    "type": "STATUS_CHANGED",
                    "description": (
                        "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a"
                    ),
                },
                {
                    "type": "STATUS_CHANGED",
                    "description": "Job state is set from SCHEDULED to RUNNING",
                },
                {
                    "type": "STATUS_CHANGED",
                    "description": "Job state is set from RUNNING to FAILED",
                },
            ],
        ),
        (
            "rescheduled after earlier stockout",
            "SCHEDULED",
            [
                {
                    "eventTime": "2026-12-23T10:00:00Z",
                    "type": "STATUS_CHANGED",
                    "description": (
                        "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a"
                    ),
                },
                {
                    "eventTime": "2026-12-23T10:05:00Z",
                    "type": "STATUS_CHANGED",
                    "description": "Job state is set from QUEUED to SCHEDULED",
                },
            ],
        ),
        (
            "failed for another reason after rescheduling",
            "FAILED",
            [
                {
                    "eventTime": "2026-12-23T10:00:00Z",
                    "type": "STATUS_CHANGED",
                    "description": (
                        "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a"
                    ),
                },
                {
                    "eventTime": "2026-12-23T10:05:00Z",
                    "type": "STATUS_CHANGED",
                    "description": "Job state is set from QUEUED to SCHEDULED",
                },
                {
                    "eventTime": "2026-12-23T10:06:00Z",
                    "type": "STATUS_CHANGED",
                    "description": "Failed due to PERMISSION_DENIED",
                },
            ],
        ),
    ):
      with self.subTest(case=case_name):
        job = {
            "name": "projects/proj/locations/us-central1/jobs/gpu-neg",
            "allocationPolicy": {
                "instances": [{"policy": {"machineType": "g2-standard-24"}}]
            },
            "status": {"state": state, "statusEvents": events},
        }
        self.assertIsNone(jobs.capacity_error_hint(job, "us-central1"))

    # Refreshed VM stockout with newer nanosecond eventTime and RESOURCE_EXHAUSTED
    # type is classified as capacity stockout (not quota), even if stored earlier
    # in the statusEvents array than `from QUEUED to SCHEDULED`.
    refreshed_stockout = {
        "name": "projects/proj/locations/us-central1/jobs/gpu-refreshed",
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "g2-standard-4"}}]
        },
        "status": {
            "state": "SCHEDULED",
            "statusEvents": [
                {
                    "eventTime": "2026-12-23T10:05:00.123456789Z",
                    "type": "RESOURCE_EXHAUSTED",
                    "description": (
                        "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a"
                    ),
                },
                {
                    "eventTime": "2026-12-23T10:00:00.000000001Z",
                    "description": "Job state is set from QUEUED to SCHEDULED",
                },
            ],
        },
    }
    refreshed_hint = jobs.capacity_error_hint(refreshed_stockout, "us-central1")
    self.assertIsNotNone(refreshed_hint)
    assert refreshed_hint is not None
    self.assertIn("No capacity", refreshed_hint)
    self.assertNotIn("Quota exceeded", refreshed_hint)

    # Invalid calendar timestamp falls back to raw order without crashing.
    bad_ts_job = {
        "name": "projects/proj/locations/us-central1/jobs/gpu-badts",
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "g2-standard-4"}}]
        },
        "status": {
            "state": "FAILED",
            "statusEvents": [{
                "eventTime": "2026-99-99T00:00:00Z",
                "description": "CODE_GCE_QUOTA_EXCEEDED",
            }],
        },
    }
    bad_ts_hint = jobs.capacity_error_hint(bad_ts_job, "us-central1")
    self.assertIsNotNone(bad_ts_hint)
    assert bad_ts_hint is not None
    self.assertIn("Quota exceeded", bad_ts_hint)


if __name__ == "__main__":
  unittest.main()
