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


if __name__ == "__main__":
  unittest.main()
