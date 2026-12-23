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

"""Unit tests for csw_batch_mcp.tools (no network)."""

from __future__ import annotations

import base64
import json
import unittest
from unittest import mock
import urllib.parse

from csw_batch_mcp import auth
from csw_batch_mcp import config
from csw_batch_mcp import confirm
from csw_batch_mcp import jobs
from csw_batch_mcp import tools

_SA_TOK = "SECRET-RUNTIME-SA-TOKEN"
_USER = "u@corp.example"
_USER_HASH = auth.user_audit_hash(_USER)
_OUT_PREFIX = f"{_USER_HASH}/o/j1/"
_OUT_URI = f"gs://out-bkt/{_OUT_PREFIX}"

_ENV = {
    "BATCH_PROJECT": "proj",
    "JOB_SERVICE_ACCOUNT": "job@proj.iam.gserviceaccount.com",
    "ALLOWED_BUCKETS": "data-bkt/data/,gs://out-bkt",
    "ALLOWED_CLIENT_IDS": "client-1",
    "ALLOWED_USERS": _USER,
    "BATCH_NETWORK": "projects/proj/global/networks/default",
    "BATCH_SUBNETWORK": "projects/proj/regions/us-central1/subnetworks/default",
}


def _cfg(**overrides: str) -> config.Config:
  return config.Config.from_env(dict(_ENV, **overrides))


def _job(
    job_id: str = "j1",
    user: str = _USER,
    created_via: str = jobs.JOB_LABEL,
    output: str | None = None,
    state: str = "SUCCEEDED",
    uid: str = "uid-1",
    task_count: int = 2,
) -> dict[str, object]:
  if output is None:
    output = f"gs://out-bkt/{auth.user_audit_hash(user)}/o/{job_id}/"
  return {
      "name": f"projects/proj/locations/us-central1/jobs/{job_id}",
      "uid": uid,
      "createTime": "2026-12-14T10:00:00Z",
      "labels": {
          "created-via": created_via,
          "requested-by": jobs.user_label(user),
      },
      "status": {"state": state},
      "taskGroups": [{
          "taskCount": str(task_count),
          "parallelism": "2",
          "taskSpec": {"environment": {"variables": {"OUTPUT_URI": output}}},
      }],
  }


class ToolRegistryTest(unittest.TestCase):

  def test_lists_tools_and_respects_read_only_and_confirmation_settings(self):
    spec = tools.tools_list_result(_cfg())
    names = [item["name"] for item in spec["tools"]]
    self.assertEqual(
        names,
        [
            "submit_batch_job",
            "get_batch_job",
            "list_batch_jobs",
            "cancel_batch_job",
            "list_job_outputs",
            "read_output_text",
            "get_job_logs",
        ],
    )
    by_name = {item["name"]: item for item in spec["tools"]}
    self.assertFalse(by_name["submit_batch_job"]["annotations"]["readOnlyHint"])
    self.assertTrue(
        by_name["submit_batch_job"]["annotations"]["destructiveHint"]
    )
    self.assertFalse(
        by_name["submit_batch_job"]["inputSchema"]["additionalProperties"]
    )
    self.assertIn(
        "confirmation_token",
        by_name["submit_batch_job"]["inputSchema"]["properties"],
    )
    self.assertFalse(by_name["cancel_batch_job"]["annotations"]["readOnlyHint"])
    self.assertTrue(
        by_name["cancel_batch_job"]["annotations"]["destructiveHint"]
    )
    self.assertFalse(
        by_name["cancel_batch_job"]["inputSchema"]["additionalProperties"]
    )
    self.assertIn(
        "confirmation_token",
        by_name["cancel_batch_job"]["inputSchema"]["properties"],
    )
    self.assertNotIn(
        "mine_only", by_name["list_batch_jobs"]["inputSchema"]["properties"]
    )

    # READ_ONLY_TOOLS=true hides write tools and preview_batch_job.
    for cfg in (
        _cfg(READ_ONLY_TOOLS="true"),
        _cfg(
            READ_ONLY_TOOLS="true",
            CONFIRMATION_MODE="platform",
            CONFIRMATION_KEY="test-confirmation-key-1234567890",
        ),
    ):
      ro_spec = tools.tools_list_result(cfg)
      self.assertEqual(
          [item["name"] for item in ro_spec["tools"]],
          [
              "get_batch_job",
              "list_batch_jobs",
              "list_job_outputs",
              "read_output_text",
              "get_job_logs",
          ],
      )

    # CONFIRMATION_MODE=platform exposes read-only preview_batch_job, requires
    # token + max_cost_usd + 8 card_fields on submit, and single-call cancel.
    plat_tools = {
        item["name"]: item
        for item in tools.tools_list_result(
            _cfg(
                CONFIRMATION_MODE="platform",
                CONFIRMATION_KEY="test-confirmation-key-1234567890",
            )
        )["tools"]
    }
    self.assertIn("preview_batch_job", plat_tools)
    self.assertTrue(
        plat_tools["preview_batch_job"]["annotations"]["readOnlyHint"]
    )
    self.assertFalse(
        plat_tools["preview_batch_job"]["annotations"]["destructiveHint"]
    )
    self.assertNotIn(
        "confirmation_token",
        plat_tools["preview_batch_job"]["inputSchema"]["properties"],
    )
    self.assertEqual(
        plat_tools["submit_batch_job"]["inputSchema"]["required"],
        [
            "output_uri",
            "confirmation_token",
            "max_cost_usd",
            *confirm.CARD_FIELD_KEYS,
        ],
    )
    self.assertEqual(
        plat_tools["submit_batch_job"]["inputSchema"]["properties"][
            "max_cost_usd"
        ]["type"],
        "number",
    )
    self.assertFalse(
        plat_tools["preview_batch_job"]["inputSchema"]["additionalProperties"]
    )
    self.assertFalse(
        plat_tools["submit_batch_job"]["inputSchema"]["additionalProperties"]
    )
    self.assertFalse(
        plat_tools["cancel_batch_job"]["inputSchema"]["additionalProperties"]
    )
    self.assertNotIn(
        "confirmation_token",
        plat_tools["cancel_batch_job"]["inputSchema"]["properties"],
    )
    self.assertIn("single call", plat_tools["cancel_batch_job"]["description"])

    plat_no_scripts = {
        item["name"]: item
        for item in tools.tools_list_result(
            _cfg(
                CONFIRMATION_MODE="platform",
                ALLOW_SCRIPTS="false",
                CONFIRMATION_KEY="test-confirmation-key-1234567890",
            )
        )["tools"]
    }
    self.assertEqual(
        plat_no_scripts["submit_batch_job"]["inputSchema"]["required"],
        [
            "container_image",
            "output_uri",
            "confirmation_token",
            "max_cost_usd",
            *confirm.CARD_FIELD_KEYS,
        ],
    )
    self.assertEqual(
        plat_no_scripts["preview_batch_job"]["inputSchema"]["required"],
        ["container_image", "output_uri"],
    )

    # REQUIRE_CONFIRMATION=false omits confirmation_token from write schemas.
    no_confirm = {
        item["name"]: item
        for item in tools.tools_list_result(_cfg(REQUIRE_CONFIRMATION="false"))[
            "tools"
        ]
    }
    self.assertNotIn(
        "confirmation_token",
        no_confirm["submit_batch_job"]["inputSchema"]["properties"],
    )
    self.assertNotIn(
        "pilot_job_id",
        no_confirm["submit_batch_job"]["inputSchema"]["properties"],
    )
    self.assertNotIn(
        "confirmation_token",
        no_confirm["cancel_batch_job"]["inputSchema"]["properties"],
    )

    # Dynamic schema descriptions reflect non-default config limits.
    custom = {
        item["name"]: item
        for item in tools.tools_list_result(
            _cfg(
                MAX_TASKS="12",
                MAX_PARALLELISM="4",
                MAX_RUN_SECONDS="600",
                MACHINE_TYPES="n2-standard-4",
            )
        )["tools"]
    }
    sub_props = custom["submit_batch_job"]["inputSchema"]["properties"]
    self.assertIn("1-12", sub_props["task_count"]["description"])
    self.assertIn("1-4", sub_props["parallelism"]["description"])
    self.assertIn("60-600", sub_props["max_run_seconds"]["description"])
    self.assertIn("default 600", sub_props["max_run_seconds"]["description"])
    self.assertIn(
        "default n2-standard-4", sub_props["machine_type"]["description"]
    )

    # ALLOW_SCRIPTS=false omits script and requires container_image.
    no_scripts = {
        item["name"]: item
        for item in tools.tools_list_result(_cfg(ALLOW_SCRIPTS="false"))[
            "tools"
        ]
    }
    self.assertNotIn(
        "script", no_scripts["submit_batch_job"]["inputSchema"]["properties"]
    )
    self.assertIn(
        "container_image",
        no_scripts["submit_batch_job"]["inputSchema"]["required"],
    )
    self.assertNotIn(
        "bash script", no_scripts["submit_batch_job"]["description"]
    )


class SubmitAndCancelToolsTest(unittest.TestCase):

  def test_submit_chat_confirmation_flow_and_deterministic_job_id(self):
    cfg = _cfg(CONFIRMATION_KEY="test-confirmation-key-1234567890")
    args = {
        "script": "echo hi",
        "task_count": 2,
        "output_uri": "gs://out-bkt/o",
        "input_uri": "gs://data-bkt/data",
    }
    # Step 1: validates input_uri, returns summary + token, no Batch POST.
    with mock.patch.object(
        jobs, "google_request", return_value={"items": [{"name": "data/a"}]}
    ) as req:
      resp1 = tools.tool_submit(cfg, _SA_TOK, _USER, args)
    self.assertEqual(req.call_count, 1)
    self.assertEqual(resp1["status"], "confirmation_required")
    self.assertEqual(resp1["action"], "submit_batch_job")
    planned_id = resp1["summary"]["job_id"]
    self.assertRegex(planned_id, r"^hpc-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")
    self.assertEqual(
        resp1["summary"]["output_uri"],
        f"gs://out-bkt/{_USER_HASH}/o/{planned_id}/",
    )
    tok = resp1["confirmation_token"]

    # Mutated arguments with old token are rejected (returns new summary +
    # reason, no Batch POST).
    with (
        mock.patch.object(
            jobs, "google_request", return_value={"items": [{"name": "data/a"}]}
        ) as req_mut,
        self.assertLogs(level="WARNING"),
    ):
      resp_mut = tools.tool_submit(
          cfg,
          _SA_TOK,
          _USER,
          dict(args, task_count=4, confirmation_token=tok),
      )
    self.assertEqual(req_mut.call_count, 1)
    self.assertEqual(resp_mut["status"], "confirmation_required")
    self.assertIn("reason", resp_mut)

    # Step 2: matching args + token posts to Batch with the same planned_id.
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[
            {"items": [{"name": "data/a"}]},
            _job(job_id=planned_id, state="QUEUED"),
        ],
    ) as req2:
      resp2 = tools.tool_submit(
          cfg, _SA_TOK, _USER, dict(args, confirmation_token=tok)
      )
    self.assertEqual(req2.call_count, 2)
    self.assertEqual(req2.call_args_list[1][0][0], "POST")
    self.assertTrue(
        req2.call_args_list[1][0][1].endswith(f"/jobs?jobId={planned_id}")
    )
    self.assertEqual(resp2["job_id"], planned_id)
    self.assertEqual(resp2["state"], "QUEUED")
    self.assertIn("get_batch_job", resp2["next_step"])
    # Multi-task Step 1 without pilot_job_id suggests running a 1-task pilot;
    # a 1-task job omits that suggestion.
    self.assertIn("pilot_job_id", resp1["instructions"])
    self.assertIn("estimated_max_cost_usd", resp1["summary"])
    with mock.patch.object(
        jobs, "google_request", return_value={"items": [{"name": "data/a"}]}
    ):
      resp_single = tools.tool_submit(
          cfg, _SA_TOK, _USER, dict(args, task_count=1)
      )
    self.assertNotIn(
        "Consider running a 1-task pilot", resp_single["instructions"]
    )

    # Step 1 with owned pilot_job_id includes projected wall time and cost;
    # another user's pilot_job_id is rejected, and non-string values fail.
    pilot_job = {
        "name": "projects/proj/locations/us-central1/jobs/pilot-1",
        "uid": "uid-pilot",
        "labels": {
            "created-via": jobs.JOB_LABEL,
            "requested-by": jobs.user_label(_USER),
        },
        "status": {"state": "SUCCEEDED", "runDuration": "90s"},
        "taskGroups": [{"taskCount": "1", "parallelism": "1"}],
        "allocationPolicy": {
            "instances": [{
                "policy": {
                    "machineType": "e2-standard-2",
                    "provisioningModel": "SPOT",
                }
            }]
        },
    }
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[{"items": [{"name": "data/a"}]}, pilot_job],
    ):
      resp_pilot = tools.tool_submit(
          cfg, _SA_TOK, _USER, dict(args, pilot_job_id="pilot-1")
      )
    self.assertEqual(resp_pilot["summary"]["estimated_wall_time_seconds"], 90.0)
    self.assertIn("estimated_cost_usd", resp_pilot["summary"])
    self.assertNotIn(
        "Consider running a 1-task pilot", resp_pilot["instructions"]
    )

    with (
        mock.patch.object(
            jobs,
            "google_request",
            side_effect=[
                {"items": [{"name": "data/a"}]},
                _job(job_id="pilot-2", user="other@corp.example"),
            ],
        ),
        self.assertRaises(config.ToolError),
    ):
      tools.tool_submit(cfg, _SA_TOK, _USER, dict(args, pilot_job_id="pilot-2"))

    with (
        mock.patch.object(jobs, "google_request") as req_bad_pilot,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_submit(cfg, _SA_TOK, _USER, dict(args, pilot_job_id=0))
    req_bad_pilot.assert_not_called()

    # Retrying a confirmed submit with a token-derived job_id after a timeout
    # returns HTTP 409; server recovers the owned job cleanly.
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[
            {"items": [{"name": "data/a"}]},
            jobs.HttpToolError(409, "Cloud Batch POST failed: HTTP 409"),
            _job(job_id=planned_id, state="RUNNING"),
        ],
    ):
      resp_retry = tools.tool_submit(
          cfg, _SA_TOK, _USER, dict(args, confirmation_token=tok)
      )
    self.assertEqual(resp_retry["job_id"], planned_id)
    self.assertEqual(resp_retry["state"], "RUNNING")
    self.assertIn("idempotent retry", resp_retry["note"])
    self.assertIn("get_batch_job", resp_retry["next_step"])

    # An explicit caller-chosen job_id that gets HTTP 409 must NOT silently
    # return an older existing job as a retry.
    explicit_args = dict(args, job_id="my-old-job")
    with mock.patch.object(
        jobs, "google_request", return_value={"items": [{"name": "data/a"}]}
    ):
      exp_step1 = tools.tool_submit(cfg, _SA_TOK, _USER, explicit_args)
    with (
        mock.patch.object(
            jobs,
            "google_request",
            side_effect=[
                {"items": [{"name": "data/a"}]},
                jobs.HttpToolError(409, "Cloud Batch POST failed: HTTP 409"),
            ],
        ) as req_explicit_409,
        self.assertRaises(config.ToolError) as cm_409,
    ):
      tools.tool_submit(
          cfg,
          _SA_TOK,
          _USER,
          dict(
              explicit_args, confirmation_token=exp_step1["confirmation_token"]
          ),
      )
    self.assertIn("already exists", str(cm_409.exception))
    self.assertEqual(req_explicit_409.call_count, 2)

  def test_require_confirmation_false_posts_directly(self):
    cfg = _cfg(REQUIRE_CONFIRMATION="false")
    with mock.patch.object(
        jobs, "google_request", return_value=_job(job_id="j1", state="QUEUED")
    ) as req_sub:
      res_sub = tools.tool_submit(
          cfg,
          _SA_TOK,
          _USER,
          {"script": "echo hi", "output_uri": "gs://out-bkt/o", "job_id": "j1"},
      )
    self.assertEqual(req_sub.call_count, 1)
    self.assertEqual(req_sub.call_args[0][0], "POST")
    self.assertEqual(res_sub["job_id"], "j1")

    # Explicit job_id collision returns friendly error even with
    # REQUIRE_CONFIRMATION=false.
    with (
        mock.patch.object(
            jobs,
            "google_request",
            side_effect=jobs.HttpToolError(409, "Cloud Batch POST failed"),
        ),
        self.assertRaises(config.ToolError) as cm_409,
    ):
      tools.tool_submit(
          cfg,
          _SA_TOK,
          _USER,
          {"script": "echo hi", "output_uri": "gs://out-bkt/o", "job_id": "j1"},
      )
    self.assertIn("already exists", str(cm_409.exception))

    with mock.patch.object(
        jobs, "google_request", side_effect=[_job(state="RUNNING"), {}]
    ) as req_can:
      res_can = tools.tool_cancel(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(req_can.call_count, 2)
    self.assertEqual(req_can.call_args_list[1][0][0], "POST")
    self.assertEqual(res_can["job_id"], "j1")

  def test_submit_empty_input_uri_and_platform_mode_fail_closed(self):
    cfg = _cfg(REQUIRE_CONFIRMATION="false")
    with (
        mock.patch.object(jobs, "google_request", return_value={}),
        self.assertRaises(config.ToolError),
    ):
      tools.tool_submit(
          cfg,
          _SA_TOK,
          _USER,
          {
              "script": "echo hi",
              "input_uri": "gs://data-bkt/data/empty",
              "output_uri": "gs://out-bkt/o",
          },
      )

  def test_platform_mode_preview_card_fields_and_submit_flow(self):
    cfg = _cfg(
        CONFIRMATION_MODE="platform",
        CONFIRMATION_KEY="test-confirmation-key-1234567890",
        MACHINE_TYPES="e2-standard-4,e2-standard-2",
    )
    args = {
        "container_image": "us-docker.pkg.dev/p/r/tool@sha256:" + "a" * 64,
        "command": ["tool", "-i", "/mnt/disks/input/a.txt"],
        "task_count": 10,
        "parallelism": 10,
        "machine_type": "e2-standard-4",
        "spot": True,
        "max_run_seconds": 600,
        "max_retry_count": 1,
        "input_uri": "gs://data-bkt/data/f1",
        "output_uri": "gs://out-bkt/o",
        "job_id": "r5-bs",
        "pilot_job_id": "pilot-1",
    }
    pilot = _job(job_id="pilot-1", state="SUCCEEDED")
    pilot["status"]["runDuration"] = "100s"
    pilot["allocationPolicy"] = {
        "instances": [{
            "policy": {
                "machineType": "e2-standard-4",
                "provisioningModel": "SPOT",
            }
        }]
    }
    # Extra or card-field keys and non-string id args are rejected by preview
    # so callers cannot crowd out the 8 server-computed card rows.
    for label, bad_preview in (
        ("card field key", dict(args, Tasks="spoofed")),
        ("leading sort key", dict(args, A0="fake")),
        ("uppercase collision key", dict(args, MAX_COST="$0.01")),
        ("non-string job_id", dict(args, job_id=123)),
        ("non-string pilot_job_id", dict(args, pilot_job_id=456)),
    ):
      with (
          self.subTest(preview_bad=label),
          mock.patch.object(jobs, "google_request") as req_prev_bad,
          self.assertRaises(config.ToolError),
      ):
        tools.tool_preview(cfg, _SA_TOK, _USER, bad_preview)
      req_prev_bad.assert_not_called()

    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[{"items": [{"name": "data/f1/a"}]}, pilot],
    ) as req:
      prev = tools.tool_preview(cfg, _SA_TOK, _USER, args)
    self.assertEqual(req.call_count, 2)
    self.assertEqual(prev["status"], "preview_ready")
    self.assertEqual(prev["action"], "submit_batch_job")
    self.assertIn("card_fields", prev["instructions"])
    self.assertNotIn("If you have not run a 1-task pilot", prev["instructions"])
    card = prev["card_fields"]
    self.assertEqual(
        card,
        {
            "Estimate": "$0.02 total, ~2 min wall (from pilot pilot-1)",
            "Input": "gs://data-bkt/data/f1/",
            "Machine": "e2-standard-4, Spot VMs",
            "MaxCost": (
                "$0.27 VM-time ceiling (list price, full time limit + retries)"
            ),
            "Output": f"gs://out-bkt/{_USER_HASH}/o/r5-bs/",
            "Program": (
                "us-docker.pkg.dev/p/r/tool@sha256:aaaaaaaaaaaa tool -i"
                " /mnt/disks/input/a.txt"
            ),
            "Tasks": "10 (10 at a time), up to 1 retry each",
            "TimeLimit": "600s per task",
        },
    )
    submit_args = dict(
        args,
        confirmation_token=prev["confirmation_token"],
        max_cost_usd=prev["summary"]["estimated_max_cost_usd"],
        **card,
    )
    # Capitalized card_fields sort before all lowercase arguments so they
    # fill the first 8 rows of the permission card.
    self.assertEqual(
        tuple(sorted(submit_args)[: len(confirm.CARD_FIELD_KEYS)]),
        confirm.CARD_FIELD_KEYS,
    )
    self.assertLessEqual(len(confirm.CARD_FIELD_KEYS), 8)

    # Tampered/missing card fields, chat token, wrong user, and bad max_cost_usd
    # are rejected before any Batch POST.
    chat_tok = confirm.make_confirmation_token(
        _cfg(CONFIRMATION_KEY="test-confirmation-key-1234567890"),
        "submit_batch_job",
        _USER,
        args,
    )
    missing_card = dict(submit_args)
    del missing_card["MaxCost"]
    missing_cost = dict(submit_args)
    del missing_cost["max_cost_usd"]
    for label, bad_args, caller, expected in (
        (
            "unexpected leading key",
            dict(submit_args, A0="fake"),
            _USER,
            "unexpected argument",
        ),
        (
            "unexpected uppercase key",
            dict(submit_args, MAX_COST="$0.01"),
            _USER,
            "unexpected argument",
        ),
        ("missing token", args, _USER, "card_fields"),
        (
            "chat token",
            dict(submit_args, confirmation_token=chat_tok),
            _USER,
            "card_fields",
        ),
        ("wrong caller", submit_args, "other@corp.example", "card_fields"),
        (
            "tampered card field",
            dict(submit_args, Tasks="1 (1 at a time), up to 1 retry each"),
            _USER,
            "card_fields",
        ),
        ("missing card field", missing_card, _USER, "card_fields"),
        (
            "tampered task_count",
            dict(submit_args, task_count=20),
            _USER,
            "card_fields",
        ),
        ("missing max_cost_usd", missing_cost, _USER, "max_cost_usd"),
        (
            "low max_cost_usd",
            dict(submit_args, max_cost_usd=0.05),
            _USER,
            "below the server's estimated maximum",
        ),
        (
            "bool max_cost_usd",
            dict(submit_args, max_cost_usd=True),
            _USER,
            "finite non-negative",
        ),
        (
            "oversized serialized submit args",
            dict(
                submit_args,
                command=["tool", "x" * tools.MAX_TOOL_ARGS_BYTES],
            ),
            _USER,
            "limits serialized job arguments",
        ),
    ):
      with (
          self.subTest(label=label),
          mock.patch.object(jobs, "google_request") as req_bad,
      ):
        with self.assertRaises(config.ToolError) as ctx:
          tools.tool_submit(cfg, _SA_TOK, caller, bad_args)
        self.assertIn(expected, str(ctx.exception))
        req_bad.assert_not_called()

    # Invalid-token submit with bad job arguments still fails token check and
    # logs confirmation rejected before calling build_job.
    with (
        mock.patch.object(
            jobs, "build_job", side_effect=AssertionError("should not build")
        ),
        self.assertLogs(level="WARNING") as rej_logs,
        self.assertRaises(config.ToolError) as ctx_rej,
    ):
      tools.tool_submit(
          cfg, _SA_TOK, _USER, {"task_count": 9999, "confirmation_token": "bad"}
      )
    self.assertIn("card_fields", str(ctx_rej.exception))
    self.assertIn("confirmation rejected", "\n".join(rej_logs.output))

    # Oversized script/command, oversized unknown key (before unknown-key echo),
    # and near-cap args that overflow once card_fields + token are added are
    # all rejected at preview so card parser limits cannot blank out rows.
    for label, big_args in (
        (
            "oversized script",
            {
                "script": "echo " + ("a" * tools.MAX_TOOL_ARGS_BYTES),
                "output_uri": "gs://out-bkt/o",
            },
        ),
        (
            "oversized unknown key rejected before echoing key",
            {
                "script": "echo hi",
                "output_uri": "gs://out-bkt/o",
                "K" * tools.MAX_TOOL_ARGS_BYTES: "x",
            },
        ),
        (
            "near-cap args overflow once card_fields and token are added",
            {
                "script": "a" * (tools.MAX_TOOL_ARGS_BYTES - 250),
                "output_uri": "gs://out-bkt/o",
            },
        ),
    ):
      with (
          self.subTest(label=label),
          mock.patch.object(jobs, "google_request") as req_big,
          self.assertRaises(config.ToolError) as ctx_big,
      ):
        tools.tool_preview(cfg, _SA_TOK, _USER, big_args)
      self.assertIn("limits serialized job arguments", str(ctx_big.exception))
      req_big.assert_not_called()

    # Valid submit posts Batch job without leaking card_fields into the body.
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[{"items": [{"name": "data/f1/a"}]}, _job(job_id="r5-bs")],
    ) as req_ok:
      created = tools.tool_submit(cfg, _SA_TOK, _USER, submit_args)
    self.assertEqual([c[0][0] for c in req_ok.call_args_list], ["GET", "POST"])
    self.assertNotIn("Tasks", json.dumps(req_ok.call_args_list[1][0][3]))
    self.assertEqual(created["job_id"], "r5-bs")

    # Auto-generated job_id stays deterministic from preview to submit and
    # recovers idempotently on HTTP 409.
    auto_args = {
        "script": "#!/bin/bash\necho hi > $OUTPUT_DIR/a.txt\n",
        "task_count": 2,
        "output_uri": "gs://out-bkt/o",
    }
    with mock.patch.object(jobs, "google_request"):
      auto_prev = tools.tool_preview(cfg, _SA_TOK, _USER, auto_args)
    self.assertIn(
        "If you have not run a 1-task pilot", auto_prev["instructions"]
    )
    auto_id = auto_prev["summary"]["job_id"]
    self.assertEqual(
        auto_prev["card_fields"]["Output"],
        f"gs://out-bkt/{_USER_HASH}/o/{auto_id}/",
    )
    auto_submit = dict(
        auto_args,
        confirmation_token=auto_prev["confirmation_token"],
        max_cost_usd=auto_prev["summary"]["estimated_max_cost_usd"],
        **auto_prev["card_fields"],
    )
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[
            jobs.HttpToolError(409, "already exists"),
            _job(job_id=auto_id, state="RUNNING"),
        ],
    ):
      retry_resp = tools.tool_submit(cfg, _SA_TOK, _USER, auto_submit)
    self.assertEqual(retry_resp["job_id"], auto_id)
    self.assertIn("idempotent retry", retry_resp["note"])
    self.assertIn("get_batch_job", retry_resp["next_step"])

  def test_rejects_unknown_and_oversized_args_in_all_confirmation_modes(self):
    chat_cfg = _cfg(CONFIRMATION_KEY="test-confirmation-key-1234567890")
    no_confirm_cfg = _cfg(REQUIRE_CONFIRMATION="false")
    plat_cfg = _cfg(
        CONFIRMATION_MODE="platform",
        CONFIRMATION_KEY="test-confirmation-key-1234567890",
    )

    # additionalProperties is false on every tool in every mode.
    for cfg in (chat_cfg, no_confirm_cfg, plat_cfg):
      spec = {t["name"]: t for t in tools.tools_list_result(cfg)["tools"]}
      for name, tool_spec in spec.items():
        with self.subTest(mode=cfg.confirmation_mode, tool=name):
          self.assertFalse(tool_spec["inputSchema"]["additionalProperties"])
      self.assertTrue(
          spec["submit_batch_job"]["annotations"]["destructiveHint"]
      )

    # Unknown arguments rejected on submit_batch_job in chat and no-confirm modes.
    for label, cfg, bad_args in (
        (
            "chat unknown key",
            chat_cfg,
            {"script": "echo hi", "output_uri": "gs://out-bkt/o", "A0": "fake"},
        ),
        (
            "no-confirm unknown key",
            no_confirm_cfg,
            {"script": "echo hi", "output_uri": "gs://out-bkt/o", "extra": 1},
        ),
        (
            "no-confirm rejects confirmation_token",
            no_confirm_cfg,
            {
                "script": "echo hi",
                "output_uri": "gs://out-bkt/o",
                "confirmation_token": "tok",
            },
        ),
    ):
      with (
          self.subTest(label=label),
          mock.patch.object(jobs, "google_request") as req,
          self.assertRaises(config.ToolError) as ctx,
      ):
        tools.tool_submit(cfg, _SA_TOK, _USER, bad_args)
      self.assertIn("unexpected argument", str(ctx.exception))
      req.assert_not_called()

    # Oversized submit arguments rejected in chat and no-confirm modes.
    oversized_script = "echo " + ("a" * tools.MAX_TOOL_ARGS_BYTES)
    for label, cfg in (
        ("chat oversized submit", chat_cfg),
        ("no-confirm oversized submit", no_confirm_cfg),
    ):
      with (
          self.subTest(label=label),
          mock.patch.object(jobs, "google_request") as req,
          self.assertRaises(config.ToolError) as ctx,
      ):
        tools.tool_submit(
            cfg,
            _SA_TOK,
            _USER,
            {"script": oversized_script, "output_uri": "gs://out-bkt/o"},
        )
      self.assertIn("limits serialized job arguments", str(ctx.exception))
      req.assert_not_called()

    # Chat mode also rejects scripts that would overflow 44 KiB once
    # confirmation_token is added on the second call.
    near_cap_script = "a" * (tools.MAX_TOOL_ARGS_BYTES - 60)
    with (
        mock.patch.object(jobs, "google_request") as req,
        self.assertRaises(config.ToolError) as ctx,
    ):
      tools.tool_submit(
          chat_cfg,
          _SA_TOK,
          _USER,
          {"script": near_cap_script, "output_uri": "gs://out-bkt/o"},
      )
    self.assertIn("limits serialized job arguments", str(ctx.exception))
    req.assert_not_called()

    # Unknown and oversized arguments rejected on cancel_batch_job in all modes.
    for label, cfg, bad_cancel, expected in (
        (
            "chat cancel unknown key",
            chat_cfg,
            {"job_id": "j1", "A0": "fake"},
            "unexpected argument",
        ),
        (
            "no-confirm cancel unknown key",
            no_confirm_cfg,
            {"job_id": "j1", "confirmation_token": "tok"},
            "unexpected argument",
        ),
        (
            "platform cancel unknown key",
            plat_cfg,
            {"job_id": "j1", "confirmation_token": "tok"},
            "unexpected argument",
        ),
        (
            "chat cancel oversized",
            chat_cfg,
            {
                "job_id": "j1",
                "confirmation_token": "x" * tools.MAX_TOOL_ARGS_BYTES,
            },
            "limits serialized job arguments",
        ),
        (
            "no-confirm cancel oversized",
            no_confirm_cfg,
            {"job_id": "j" * tools.MAX_TOOL_ARGS_BYTES},
            "limits serialized job arguments",
        ),
        (
            "platform cancel oversized",
            plat_cfg,
            {"job_id": "j" * tools.MAX_TOOL_ARGS_BYTES},
            "limits serialized job arguments",
        ),
        (
            "chat cancel oversized unknown key rejected before echoing key",
            chat_cfg,
            {"job_id": "j1", "K" * tools.MAX_TOOL_ARGS_BYTES: "x"},
            "limits serialized job arguments",
        ),
    ):
      with (
          self.subTest(label=label),
          mock.patch.object(jobs, "google_request") as req,
          self.assertRaises(config.ToolError) as ctx,
      ):
        tools.tool_cancel(cfg, _SA_TOK, _USER, bad_cancel)
      self.assertIn(expected, str(ctx.exception))
      req.assert_not_called()

    # Read-only tools also reject unknown and oversized arguments uniformly.
    for tool_fn, base_args in (
        (tools.tool_get, {"job_id": "j1"}),
        (tools.tool_list, {}),
        (tools.tool_outputs, {"job_id": "j1"}),
        (tools.tool_read, {"job_id": "j1", "uri": f"{_OUT_URI}0.txt"}),
        (tools.tool_logs, {"job_id": "j1"}),
    ):
      for label, extra, expected in (
          ("unknown key", {"A0": "fake"}, "unexpected argument"),
          (
              "oversized",
              {"K" * tools.MAX_TOOL_ARGS_BYTES: "x"},
              "limits serialized job arguments",
          ),
      ):
        with (
            self.subTest(tool=tool_fn.__name__, label=label),
            mock.patch.object(jobs, "google_request") as req,
            self.assertRaises(config.ToolError) as ctx,
        ):
          tool_fn(chat_cfg, _SA_TOK, _USER, dict(base_args, **extra))
        self.assertIn(expected, str(ctx.exception))
        req.assert_not_called()

  def test_platform_mode_cancel_is_single_call_with_ownership(self):
    cfg = _cfg(
        CONFIRMATION_MODE="platform",
        CONFIRMATION_KEY="test-confirmation-key-1234567890",
    )
    # Extra keys are rejected before any Batch call so they cannot displace
    # job_id on the platform permission card.
    with (
        mock.patch.object(jobs, "google_request") as req_bad,
        self.assertRaises(config.ToolError) as ctx,
    ):
      tools.tool_cancel(
          cfg, _SA_TOK, _USER, {"job_id": "j1", "A0": "harmless-job"}
      )
    self.assertIn("unexpected argument", str(ctx.exception))
    req_bad.assert_not_called()

    with (
        mock.patch.object(
            jobs, "google_request", return_value=_job(user="other@corp.example")
        ) as req_other,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_cancel(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(req_other.call_count, 1)

    with mock.patch.object(
        jobs, "google_request", side_effect=[_job(state="RUNNING"), {}]
    ) as req_ok:
      resp = tools.tool_cancel(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual([c[0][0] for c in req_ok.call_args_list], ["GET", "POST"])
    self.assertTrue(
        req_ok.call_args_list[1][0][1].endswith(
            "/projects/proj/locations/us-central1/jobs/j1:cancel"
        )
    )
    self.assertEqual(resp["job_id"], "j1")

  def test_cancel_chat_confirmation_and_ownership(self):
    cfg = _cfg(CONFIRMATION_KEY="test-confirmation-key-1234567890")
    # Unowned job refused before confirmation or cancel.
    with (
        mock.patch.object(
            jobs, "google_request", return_value=_job(user="other@corp.example")
        ) as req_other,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_cancel(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(req_other.call_count, 1)

    # Step 1: returns confirmation summary + token, no :cancel POST.
    with mock.patch.object(
        jobs, "google_request", return_value=_job(state="RUNNING")
    ) as req1:
      resp1 = tools.tool_cancel(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(req1.call_count, 1)
    self.assertEqual(resp1["status"], "confirmation_required")
    self.assertEqual(resp1["action"], "cancel_batch_job")
    tok = resp1["confirmation_token"]

    # Cancel token is bound to immutable job uid: recreating j1 with a new uid
    # rejects the previous cancel token.
    with (
        mock.patch.object(
            jobs,
            "google_request",
            return_value=_job(state="RUNNING", uid="uid-2"),
        ) as req_recreated,
        self.assertLogs(level="WARNING"),
    ):
      resp_recreated = tools.tool_cancel(
          cfg, _SA_TOK, _USER, {"job_id": "j1", "confirmation_token": tok}
      )
    self.assertEqual(req_recreated.call_count, 1)
    self.assertEqual(resp_recreated["status"], "confirmation_required")
    self.assertIn("reason", resp_recreated)

    # Step 2: valid token posts :cancel to validated resource name.
    with mock.patch.object(
        jobs, "google_request", side_effect=[_job(state="RUNNING"), {}]
    ) as req2:
      resp2 = tools.tool_cancel(
          cfg, _SA_TOK, _USER, {"job_id": "j1", "confirmation_token": tok}
      )
    self.assertEqual(req2.call_count, 2)
    self.assertEqual(req2.call_args_list[1][0][0], "POST")
    self.assertTrue(
        req2.call_args_list[1][0][1].endswith(
            "/projects/proj/locations/us-central1/jobs/j1:cancel"
        )
    )
    self.assertEqual(resp2["job_id"], "j1")


class GetAndListToolsTest(unittest.TestCase):

  def test_get_batch_job_returns_owned_summary_and_rejects_others(self):
    cfg = _cfg()
    with mock.patch.object(jobs, "google_request", return_value=_job()):
      summary = tools.tool_get(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(summary["job_id"], "j1")
    self.assertEqual(summary["state"], "SUCCEEDED")
    self.assertEqual(summary["output_uri"], _OUT_URI)
    self.assertNotIn("next_step", summary)

    with mock.patch.object(
        jobs, "google_request", return_value=_job(state="RUNNING")
    ):
      running = tools.tool_get(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertIn("get_batch_job", running["next_step"])

    with (
        mock.patch.object(
            jobs, "google_request", return_value=_job(user="other@corp.example")
        ),
        self.assertRaises(config.ToolError),
    ):
      tools.tool_get(cfg, _SA_TOK, _USER, {"job_id": "j1"})

  def test_list_batch_jobs_paginates_filters_client_side_and_tracks_truncated(
      self,
  ):
    cfg = _cfg()
    # Page 1 has no matching jobs (other users filled the page) + nextPageToken.
    page1 = {"jobs": [], "nextPageToken": "p2"}
    # Page 2 has another user's job (must be dropped client-side) plus 2 owned.
    page2 = {
        "jobs": [
            _job(job_id="other-1", user="other@corp.example"),
            _job(job_id="j1"),
            _job(job_id="j2"),
        ]
    }
    with mock.patch.object(
        jobs, "google_request", side_effect=[page1, page2]
    ) as req:
      result = tools.tool_list(cfg, _SA_TOK, _USER, {"limit": 1})
    url1 = urllib.parse.unquote(req.call_args_list[0][0][1])
    self.assertIn(f'labels.created-via="{jobs.JOB_LABEL}"', url1)
    self.assertIn(f'labels.requested-by="{jobs.user_label(_USER)}"', url1)
    self.assertIn("pageSize=100", url1)
    self.assertIn("pageToken=p2", req.call_args_list[1][0][1])
    self.assertEqual([j["job_id"] for j in result["jobs"]], ["j1"])
    self.assertTrue(result["truncated"])

    # Expired deadline before first page raises ToolError instead of empty list.
    with (
        mock.patch.object(jobs, "google_request") as req_expired,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_list(cfg, _SA_TOK, _USER, {}, deadline=0.0)
    req_expired.assert_not_called()

    # Same for tool_outputs and tool_logs if budget expires right after
    # owned_job succeeds.
    for fn in (tools.tool_outputs, tools.tool_logs):
      with (
          self.subTest(expired_page0=fn.__name__),
          mock.patch.object(jobs, "owned_job", return_value=_job()),
          mock.patch.object(jobs, "google_request") as req_page0,
          self.assertRaises(config.ToolError),
      ):
        fn(cfg, _SA_TOK, _USER, {"job_id": "j1"}, deadline=0.0)
      req_page0.assert_not_called()


class OutputToolsTest(unittest.TestCase):

  def test_list_job_outputs_paginates_and_marks_large_objects(self):
    cfg = _cfg()
    special_name = f'{_OUT_PREFIX}it\'s "quoted"; id.txt'
    page1 = {
        "items": [{"name": special_name, "size": "10", "updated": "t1"}],
        "nextPageToken": "tok-2",
    }
    page2 = {
        "items": [
            {"name": f"{_OUT_PREFIX}big.bin", "size": str(9 * 1024 * 1024)},
        ]
    }
    with mock.patch.object(
        jobs, "google_request", side_effect=[_job(), page1, page2]
    ) as req:
      result = tools.tool_outputs(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(result["output_uri"], _OUT_URI)
    self.assertFalse(result["truncated"])
    self.assertEqual(
        [o["fetchable_with_gcs_connector"] for o in result["objects"]],
        [True, False],
    )
    self.assertEqual(
        result["objects"][0]["read_object"],
        {"bucketName": "out-bkt", "objectName": special_name},
    )
    self.assertNotIn("read_object", result["objects"][1])
    self.assertIn("warning", result)
    self.assertIn(
        urllib.parse.quote(_OUT_PREFIX, safe=""), req.call_args_list[1][0][1]
    )
    self.assertIn("pageToken=tok-2", req.call_args_list[2][0][1])

    # Reaching limit with nextPageToken still set marks truncated=True.
    with mock.patch.object(jobs, "google_request", side_effect=[_job(), page1]):
      limited = tools.tool_outputs(
          cfg, _SA_TOK, _USER, {"job_id": "j1", "limit": 1}
      )
    self.assertTrue(limited["truncated"])
    self.assertEqual(len(limited["objects"]), 1)

    # Invalid limit fails before calling Batch.
    with (
        mock.patch.object(jobs, "google_request") as req_bad,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_outputs(cfg, _SA_TOK, _USER, {"job_id": "j1", "limit": 0})
    req_bad.assert_not_called()

  def test_list_job_outputs_stops_on_repeated_page_token(self):
    cfg = _cfg()
    page = {
        "items": [{"name": f"{_OUT_PREFIX}0.txt", "size": "1"}],
        "nextPageToken": "loop",
    }
    with mock.patch.object(
        jobs, "google_request", side_effect=[_job(), page, page]
    ) as req:
      result = tools.tool_outputs(
          cfg, _SA_TOK, _USER, {"job_id": "j1", "limit": 10}
      )
    # 1 job GET + 2 listing pages (stopped when "loop" repeated).
    self.assertEqual(req.call_count, 3)
    self.assertFalse(result["truncated"])

  def test_read_tools_refuse_others_and_unowned_jobs(self):
    cfg = _cfg()
    for bad_job in (_job(user="v@corp.example"), _job(created_via="other")):
      for fn, args in (
          (tools.tool_outputs, {"job_id": "j1"}),
          (
              tools.tool_read,
              {"job_id": "j1", "uri": f"{_OUT_URI}0.txt"},
          ),
          (tools.tool_logs, {"job_id": "j1"}),
      ):
        with (
            self.subTest(fn=fn.__name__, labels=bad_job["labels"]),
            mock.patch.object(
                jobs, "google_request", return_value=bad_job
            ) as req,
            self.assertRaises(config.ToolError),
        ):
          fn(cfg, _SA_TOK, _USER, args)
        self.assertEqual(req.call_count, 1)

  def test_read_output_text_enforces_prefix_and_handles_empty_utf8_base64(self):
    cfg = _cfg()
    for local_bad in (
        _OUT_URI,
        f"{_OUT_URI}../j2/0.txt",
    ):
      with (
          self.subTest(local_bad=local_bad),
          mock.patch.object(jobs, "google_request") as req,
          self.assertRaises(config.ToolError),
      ):
        tools.tool_read(cfg, _SA_TOK, _USER, {"job_id": "j1", "uri": local_bad})
      req.assert_not_called()

    for out_of_scope_uri in (
        f"gs://out-bkt/{_USER_HASH}/o/j2/0.txt",
        f"gs://out-bkt/{_USER_HASH}/o/j1",
        f"gs://out-bkt/{_USER_HASH}/o/j10/x",
        f"gs://data-bkt/data/{_OUT_PREFIX}0.txt",
    ):
      with (
          self.subTest(out_of_scope_uri=out_of_scope_uri),
          mock.patch.object(jobs, "google_request", return_value=_job()) as req,
          self.assertRaises(config.ToolError),
      ):
        tools.tool_read(
            cfg, _SA_TOK, _USER, {"job_id": "j1", "uri": out_of_scope_uri}
        )
      self.assertEqual(req.call_count, 1)

    # Empty object skips Range GET (avoids HTTP 416).
    with (
        mock.patch.object(
            jobs, "google_request", side_effect=[_job(), {"size": "0"}]
        ),
        mock.patch.object(jobs, "google_get_bytes") as get_bytes,
    ):
      res = tools.tool_read(
          cfg, _SA_TOK, _USER, {"job_id": "j1", "uri": f"{_OUT_URI}e"}
      )
    self.assertEqual(
        (res["content"], res["truncated"], res["encoding"]),
        ("", False, "utf-8"),
    )
    get_bytes.assert_not_called()

    # Special object characters (e.g. brackets) and truncated multi-byte UTF-8
    # decode cleanly without falling back to base64.
    partial_utf8 = "héllo".encode("utf-8")[:2]
    with (
        mock.patch.object(
            jobs, "google_request", side_effect=[_job(), {"size": "6"}]
        ),
        mock.patch.object(jobs, "google_get_bytes", return_value=partial_utf8),
    ):
      res = tools.tool_read(
          cfg,
          _SA_TOK,
          _USER,
          {
              "job_id": "j1",
              "uri": f"{_OUT_URI}run[1].log",
              "max_bytes": 2,
          },
      )
    self.assertEqual(res["content"], "h")
    self.assertEqual(res["returned_bytes"], 2)
    self.assertTrue(res["truncated"])
    self.assertEqual(res["encoding"], "utf-8")

    # Transcoded / growing object returning more than max_bytes despite smaller
    # metadata size is still detected as truncated and sliced to max_bytes.
    with (
        mock.patch.object(
            jobs, "google_request", side_effect=[_job(), {"size": "3"}]
        ),
        mock.patch.object(
            jobs, "google_get_bytes", return_value="hél".encode("utf-8")
        ) as get_transcoded,
    ):
      res = tools.tool_read(
          cfg,
          _SA_TOK,
          _USER,
          {"job_id": "j1", "uri": f"{_OUT_URI}g.gz", "max_bytes": 2},
      )
    self.assertEqual(get_transcoded.call_args[0][2], 3)
    self.assertTrue(res["truncated"])
    self.assertEqual(res["returned_bytes"], 2)
    self.assertEqual(res["encoding"], "utf-8")
    self.assertEqual(res["content"], "h")

    # Binary content and NUL/control-byte UTF-8 payloads fall back to base64.
    for raw in (b"\xff\xfe\x00", b"abc\x00def", b"esc\x1b[31m"):
      with (
          self.subTest(raw=raw),
          mock.patch.object(
              jobs,
              "google_request",
              side_effect=[_job(), {"size": str(len(raw))}],
          ),
          mock.patch.object(jobs, "google_get_bytes", return_value=raw),
      ):
        res = tools.tool_read(
            cfg, _SA_TOK, _USER, {"job_id": "j1", "uri": f"{_OUT_URI}b.bin"}
        )
      self.assertEqual(res["encoding"], "base64")
      self.assertEqual(base64.b64decode(res["content"]), raw)


class LogsToolTest(unittest.TestCase):

  def test_get_job_logs_filters_paginates_reverses_and_validates_args(self):
    cfg = _cfg()
    page1_empty = {"nextPageToken": "p2"}
    page2 = {
        "entries": [
            # Spoofed entry from another job with matching job_uid via stdout
            # JSON labels must be dropped because task_id does not match uid.
            {
                "timestamp": "2026-12-14T10:00:03Z",
                "labels": {"task_id": "other-uid-group0-0"},
                "severity": "ERROR",
                "textPayload": "spoofed",
            },
            {
                "timestamp": "2026-12-14T10:00:02Z",
                "labels": {"task_id": "uid-1-group0-3"},
                "severity": "ERROR",
                "jsonPayload": {"msg": "boom"},
            },
            {
                "timestamp": "2026-12-14T10:00:01Z",
                "labels": {"task_id": "uid-1-group0-3"},
                "severity": "INFO",
                "textPayload": "x" * 2500,
            },
        ]
    }
    # Works even when MAX_TASKS is lowered below an existing job's task_count.
    low_cap_cfg = _cfg(MAX_TASKS="2")
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[_job(task_count=4), page1_empty, page2],
    ) as req:
      result = tools.tool_logs(
          low_cap_cfg,
          _SA_TOK,
          _USER,
          {"job_id": "j1", "task_index": 3, "errors_only": True, "limit": 20},
      )
    self.assertEqual(result["job_id"], "j1")
    self.assertEqual(
        [e["time"] for e in result["entries"]],
        ["2026-12-14T10:00:01Z", "2026-12-14T10:00:02Z"],
    )
    self.assertEqual(len(result["entries"][0]["text"]), 2000)
    self.assertEqual(result["entries"][0]["task"], "3")
    self.assertIn("boom", result["entries"][1]["text"])

    body1 = req.call_args_list[1][0][3]
    self.assertIn('labels.job_uid="uid-1"', body1["filter"])
    self.assertIn('timestamp>="2026-12-14T10:00:00Z"', body1["filter"])
    self.assertIn('labels.task_id="uid-1-group0-3"', body1["filter"])
    self.assertIn("severity>=ERROR", body1["filter"])
    self.assertEqual(body1["pageSize"], 20)
    body2 = req.call_args_list[2][0][3]
    self.assertEqual(body2["pageToken"], "p2")

    # Without task_index, entries with mismatched task_id are still dropped.
    with mock.patch.object(
        jobs,
        "google_request",
        side_effect=[
            _job(task_count=4),
            {
                "entries": [
                    {
                        "timestamp": "2026-12-14T10:00:03Z",
                        "labels": {"task_id": "other-uid-group0-0"},
                        "severity": "INFO",
                        "textPayload": "spoofed",
                    },
                    {
                        "timestamp": "2026-12-14T10:00:02Z",
                        "labels": {"task_id": "uid-1-group0-1"},
                        "severity": "INFO",
                        "textPayload": "real",
                    },
                ]
            },
        ],
    ) as req_none:
      res_none = tools.tool_logs(
          cfg,
          _SA_TOK,
          _USER,
          {"job_id": "j1", "task_index": None, "errors_only": None},
      )
    self.assertEqual([e["text"] for e in res_none["entries"]], ["real"])
    self.assertNotIn(
        "severity>=ERROR", req_none.call_args_list[1][0][3]["filter"]
    )

    # task_index >= job task_count fails without querying Cloud Logging.
    with (
        mock.patch.object(
            jobs, "google_request", return_value=_job(task_count=2)
        ) as req_oob,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_logs(cfg, _SA_TOK, _USER, {"job_id": "j1", "task_index": 2})
    self.assertEqual(req_oob.call_count, 1)

    # Bad args fail before hitting Batch.
    for bad_args in (
        {"job_id": "j1", "errors_only": "false"},
        {"job_id": "j1", "task_index": -1},
        {"job_id": "j1", "task_index": True},
    ):
      with (
          self.subTest(bad_args=bad_args),
          mock.patch.object(jobs, "google_request") as req_bad_args,
          self.assertRaises(config.ToolError),
      ):
        tools.tool_logs(cfg, _SA_TOK, _USER, bad_args)
      req_bad_args.assert_not_called()

    # Forged / unsafe job uid rejected before reaching Logging API.
    with (
        mock.patch.object(
            jobs, "google_request", return_value=_job(uid='bad" OR true')
        ) as req_bad,
        self.assertRaises(config.ToolError),
    ):
      tools.tool_logs(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertEqual(req_bad.call_count, 1)


class GpuToolsTest(unittest.TestCase):

  def test_gpu_schema_and_platform_preview_submit_roundtrip(self):
    # Default CPU-only schema omits boot_disk_gb and GPU command guidance.
    cpu_tools = {t["name"]: t for t in tools.tools_list_result(_cfg())["tools"]}
    cpu_props = cpu_tools["submit_batch_job"]["inputSchema"]["properties"]
    self.assertNotIn("boot_disk_gb", cpu_props)
    self.assertEqual(
        cpu_props["command"]["description"],
        "Container command and arguments.",
    )

    # GPU+Debian schema omits the COS executable-command requirement.
    deb_cfg = _cfg(
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4",
        GPU_VM_IMAGE="batch-debian",
    )
    deb_tools = {
        t["name"]: t for t in tools.tools_list_result(deb_cfg)["tools"]
    }
    self.assertEqual(
        deb_tools["submit_batch_job"]["inputSchema"]["properties"]["command"][
            "description"
        ],
        "Container command and arguments.",
    )

    # GPU+COS schema exposes GPU shapes, caps, boot_disk_gb, COS command rule,
    # and cost cap.
    gpu_cfg = _cfg(
        CONFIRMATION_MODE="platform",
        CONFIRMATION_KEY="test-confirmation-key-1234567890",
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4,g2-standard-24",
        GPU_VM_IMAGE="cos",
        MAX_GPU_TASKS="4",
        MAX_GPU_PARALLELISM="2",
        MAX_GPU_COST_USD="10",
    )
    gpu_tools = {
        t["name"]: t for t in tools.tools_list_result(gpu_cfg)["tools"]
    }
    submit_spec = gpu_tools["submit_batch_job"]
    props = submit_spec["inputSchema"]["properties"]
    self.assertIn("boot_disk_gb", props)
    self.assertIn("GPU_VM_IMAGE=cos", props["command"]["description"])
    self.assertIn("g2-standard-24", props["machine_type"]["description"])
    self.assertIn("GPU jobs: 1-4", props["task_count"]["description"])
    self.assertIn("GPU jobs: 1-2", props["parallelism"]["description"])
    self.assertIn("reject spot=true", props["spot"]["description"])
    self.assertIn("$10.00 USD", submit_spec["description"])

    args = {
        "container_image": "us-docker.pkg.dev/proj/cuda/pytorch:cu124",
        "command": ["/bin/bash", "-c", "nvidia-smi"],
        "machine_type": "g2-standard-24",
        "boot_disk_gb": 120,
        "max_run_seconds": 600,
        "max_retry_count": 0,
        "output_uri": "gs://out-bkt/gpu",
    }
    preview = tools.tool_preview(gpu_cfg, _SA_TOK, _USER, args)
    self.assertEqual(preview["status"], "preview_ready")
    self.assertEqual(
        preview["card_fields"]["Machine"],
        "g2-standard-24 + 2x NVIDIA L4, 120GB disk, standard VMs",
    )
    self.assertEqual(preview["summary"]["boot_disk_gb"], 120)

    created_job = _job(
        job_id=preview["summary"]["job_id"],
        output=preview["summary"]["output_uri"],
        state="QUEUED",
        task_count=1,
    )
    submit_args = dict(
        args,
        **preview["card_fields"],
        confirmation_token=preview["confirmation_token"],
        max_cost_usd=preview["summary"]["estimated_max_cost_usd"],
    )
    with mock.patch.object(
        jobs, "google_request", return_value=created_job
    ) as req:
      submitted = tools.tool_submit(gpu_cfg, _SA_TOK, _USER, submit_args)
    self.assertEqual(submitted["job_id"], preview["summary"]["job_id"])
    posted_body = req.call_args[0][3]
    self.assertTrue(
        posted_body["allocationPolicy"]["instances"][0]["installGpuDrivers"]
    )
    self.assertEqual(
        posted_body["allocationPolicy"]["instances"][0]["policy"][
            "accelerators"
        ],
        [{"type": "nvidia-l4", "count": "2"}],
    )
    self.assertEqual(
        posted_body["allocationPolicy"]["instances"][0]["policy"]["bootDisk"],
        {"image": "batch-cos", "sizeGb": "120"},
    )
    self.assertEqual(
        posted_body["taskGroups"][0]["taskSpec"]["runnables"][0]["container"][
            "options"
        ],
        "--shm-size=16g",
    )

  def test_get_batch_job_and_submit_map_quota_and_stockout_errors(self):
    cfg = _cfg(
        REQUIRE_CONFIRMATION="false",
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4",
        GPU_VM_IMAGE="cos",
    )
    failed_quota_job = _job(state="FAILED")
    failed_quota_job["allocationPolicy"] = {
        "instances": [{
            "policy": {
                "machineType": "g2-standard-4",
                "accelerators": [{"type": "nvidia-l4", "count": "1"}],
            }
        }]
    }
    failed_quota_job["status"]["statusEvents"] = [
        {"description": "Failed due to CODE_GCE_QUOTA_EXCEEDED"}
    ]
    with mock.patch.object(
        jobs, "google_request", return_value=failed_quota_job
    ):
      got = tools.tool_get(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertIn("error_hint", got)
    self.assertIn("Quota exceeded", got["error_hint"])
    self.assertIn("us-central1", got["error_hint"])
    self.assertEqual(got["accelerators"], [{"type": "nvidia-l4", "count": 1}])

    # Active SCHEDULED job with quota event replaces next_step so the agent
    # stops polling instead of contradicting error_hint; READ_ONLY_TOOLS=true
    # omits cancel_batch_job from both error_hint and next_step.
    scheduled_quota_job = _job(state="SCHEDULED")
    scheduled_quota_job["allocationPolicy"] = failed_quota_job[
        "allocationPolicy"
    ]
    scheduled_quota_job["status"]["statusEvents"] = [
        {"description": "Quota 'NVIDIA_L4_GPUS' exceeded in us-central1"}
    ]
    with mock.patch.object(
        jobs, "google_request", return_value=scheduled_quota_job
    ):
      got_sched = tools.tool_get(cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertIn("Quota exceeded", got_sched["error_hint"])
    self.assertIn("Stop polling", got_sched["next_step"])
    self.assertIn("cancel_batch_job", got_sched["next_step"])

    ro_cfg = _cfg(
        READ_ONLY_TOOLS="true",
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4",
        GPU_VM_IMAGE="cos",
    )
    with mock.patch.object(
        jobs, "google_request", return_value=scheduled_quota_job
    ):
      got_ro = tools.tool_get(ro_cfg, _SA_TOK, _USER, {"job_id": "j1"})
    self.assertIn("Quota exceeded", got_ro["error_hint"])
    self.assertNotIn("cancel_batch_job", got_ro["error_hint"])
    self.assertIn("Stop polling", got_ro["next_step"])
    self.assertNotIn("cancel_batch_job", got_ro["next_step"])

    # HTTP 429 alone and RESOURCE_EXHAUSTED alone each map to a non-retrying
    # ToolError without retrying.
    for http_code, rpc_status in ((429, ""), (503, "RESOURCE_EXHAUSTED")):
      with (
          self.subTest(http_code=http_code, rpc_status=rpc_status),
          mock.patch.object(
              jobs,
              "google_request",
              side_effect=jobs.HttpToolError(
                  http_code,
                  f"Cloud Batch POST failed: HTTP {http_code}",
                  err_status=rpc_status,
              ),
          ) as req,
          self.assertRaises(config.ToolError) as err,
      ):
        tools.tool_submit(
            cfg,
            _SA_TOK,
            _USER,
            {
                "container_image": "us-docker.pkg.dev/proj/cuda/pytorch:cu124",
                "command": ["/bin/bash", "-c", "nvidia-smi"],
                "machine_type": "g2-standard-4",
                "output_uri": "gs://out-bkt/gpu",
            },
        )
      self.assertEqual(req.call_count, 1)
      self.assertIn(
          "Quota or capacity exhausted in us-central1", str(err.exception)
      )
      self.assertIn("Do not retry", str(err.exception))

    # Non-409/429/RESOURCE_EXHAUSTED HttpToolError propagates untouched.
    for http_code, rpc_status in (
        (403, "PERMISSION_DENIED"),
        (500, "INTERNAL"),
    ):
      with (
          self.subTest(passthrough=http_code),
          mock.patch.object(
              jobs,
              "google_request",
              side_effect=jobs.HttpToolError(
                  http_code,
                  f"Cloud Batch POST failed: HTTP {http_code} ({rpc_status})",
                  err_status=rpc_status,
              ),
          ),
          self.assertRaises(jobs.HttpToolError) as err,
      ):
        tools.tool_submit(
            cfg,
            _SA_TOK,
            _USER,
            {
                "container_image": "us-docker.pkg.dev/proj/cuda/pytorch:cu124",
                "command": ["/bin/bash", "-c", "nvidia-smi"],
                "machine_type": "g2-standard-4",
                "output_uri": "gs://out-bkt/gpu",
            },
        )
      self.assertEqual(err.exception.status, http_code)
      self.assertIn(rpc_status, str(err.exception))


if __name__ == "__main__":
  unittest.main()
