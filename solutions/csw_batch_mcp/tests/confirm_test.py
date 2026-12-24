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

"""Unit tests for csw_batch_mcp.confirm (no network)."""

from __future__ import annotations

import datetime
import unittest

from csw_batch_mcp import auth
from csw_batch_mcp import config
from csw_batch_mcp import confirm
from csw_batch_mcp import jobs

_USER = "u@corp.example"
_NOW = datetime.datetime(2026, 12, 14, 13, 0, 0, tzinfo=datetime.timezone.utc)
_ENV = {
    "BATCH_PROJECT": "proj",
    "JOB_SERVICE_ACCOUNT": "job@proj.iam.gserviceaccount.com",
    "ALLOWED_BUCKETS": "data-bkt/data/,gs://out-bkt",
    "ALLOWED_CLIENT_IDS": "client-1",
    "ALLOWED_USERS": _USER,
    "BATCH_NETWORK": "projects/proj/global/networks/default",
    "BATCH_SUBNETWORK": "projects/proj/regions/us-central1/subnetworks/default",
    "CONFIRMATION_KEY": "test-confirmation-key-1234567890",
}


def _cfg(**overrides: str) -> config.Config:
  return config.Config.from_env(dict(_ENV, **overrides))


class ConfirmationTokenTest(unittest.TestCase):

  def test_roundtrip_and_bindings(self):
    cfg = _cfg()
    args = {
        "script": "echo hi",
        "output_uri": "gs://out-bkt/o",
        "task_count": 2,
    }
    tok = confirm.make_confirmation_token(
        cfg, "submit_batch_job", _USER, args, now=1_800_000_000.0
    )
    self.assertTrue(
        confirm.verify_confirmation_token(
            cfg,
            "submit_batch_job",
            "U@Corp.Example",
            args,
            tok,
            now=1_800_000_100.0,
        )
    )
    # confirmation_token is ignored in the MAC payload.
    self.assertTrue(
        confirm.verify_confirmation_token(
            cfg,
            "submit_batch_job",
            _USER,
            dict(args, confirmation_token=tok),
            tok,
            now=1_800_000_100.0,
        )
    )
    job_id = confirm.confirmation_job_id(tok)
    self.assertIsNotNone(job_id)
    self.assertRegex(job_id, r"^hpc-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")

    # Fails if expired, wrong user, wrong tool, mutated args, or changed config.
    self.assertFalse(
        confirm.verify_confirmation_token(
            cfg, "submit_batch_job", _USER, args, tok, now=1_800_000_901.0
        )
    )
    self.assertFalse(
        confirm.verify_confirmation_token(
            cfg,
            "submit_batch_job",
            "other@corp.example",
            args,
            tok,
            now=1_800_000_100.0,
        )
    )
    self.assertFalse(
        confirm.verify_confirmation_token(
            cfg, "cancel_batch_job", _USER, args, tok, now=1_800_000_100.0
        )
    )
    self.assertFalse(
        confirm.verify_confirmation_token(
            cfg,
            "submit_batch_job",
            _USER,
            dict(args, task_count=3),
            tok,
            now=1_800_000_100.0,
        )
    )
    for changed_env in (
        {"BATCH_PROJECT": "other-proj"},
        {"MACHINE_TYPES": "n2-standard-4"},
        {"MAX_PARALLELISM": "4"},
        {"MAX_RUN_SECONDS": "600"},
        {"ALLOW_SCRIPTS": "false"},
        {"ALLOWED_OUTPUT_BUCKETS": "out-bkt/other/"},
        {"CONFIRMATION_KEY": "different-confirmation-key-12345"},
    ):
      with self.subTest(changed_env=changed_env):
        self.assertFalse(
            confirm.verify_confirmation_token(
                _cfg(**changed_env),
                "submit_batch_job",
                _USER,
                args,
                tok,
                now=1_800_000_100.0,
            )
        )
    for bad_tok in (
        None,
        "",
        "bad",
        "0.deadbeef." + "a" * 64,
        "999999999999.deadbeef." + "a" * 64,
        123,
    ):
      self.assertFalse(
          confirm.verify_confirmation_token(
              cfg, "submit_batch_job", _USER, args, bad_tok, now=1_800_000_100.0
          )
      )
      self.assertIsNone(confirm.confirmation_job_id(bad_tok))

  def test_submit_summary_and_confirmation_required(self):
    cfg = _cfg()
    long_script = "\n".join(f"echo line-{i}" for i in range(25))
    job_id, job = jobs.build_job(
        cfg,
        {"script": long_script, "output_uri": "gs://out-bkt/o", "job_id": "j1"},
        _USER,
        now=_NOW,
    )
    summary = confirm.submit_confirmation_summary(cfg, job_id, job)
    self.assertEqual(summary["job_id"], "j1")
    self.assertEqual(
        summary["output_uri"],
        f"gs://out-bkt/{auth.user_audit_hash(_USER)}/o/j1/",
    )
    self.assertFalse(summary["external_ip"])
    self.assertTrue(summary["script_truncated"])
    self.assertEqual(summary["script_total_lines"], 26)
    self.assertIn("script_preview_warning", summary)
    self.assertRegex(summary["script_sha256"], r"^[0-9a-f]{64}$")
    self.assertEqual(
        len(summary["script_preview"].splitlines()),
        confirm.SCRIPT_PREVIEW_LINES,
    )

    # Single huge line is also capped by SCRIPT_PREVIEW_MAX_CHARS.
    _, huge_line_job = jobs.build_job(
        cfg,
        {"script": "x" * 10000, "output_uri": "gs://out-bkt/o", "job_id": "j2"},
        _USER,
        now=_NOW,
    )
    huge_summary = confirm.submit_confirmation_summary(cfg, "j2", huge_line_job)
    self.assertTrue(huge_summary["script_truncated"])
    self.assertEqual(
        len(huge_summary["script_preview"]), confirm.SCRIPT_PREVIEW_MAX_CHARS
    )

    resp = confirm.confirmation_required(
        "submit_batch_job", summary, "tok", None
    )
    self.assertEqual(resp["status"], "confirmation_required")
    self.assertNotIn("reason", resp)

    with self.assertLogs(level="WARNING") as logs:
      rejected = confirm.confirmation_required(
          "submit_batch_job", summary, "tok2", "bad-secret-tok"
      )
    self.assertIn("reason", rejected)
    self.assertNotIn("bad-secret-tok", "\n".join(logs.output))


class CostAndPilotEstimateTest(unittest.TestCase):

  def _pilot_job(
      self,
      state: str = "SUCCEEDED",
      run_duration: str | None = "120.5s",
      task_count: int = 1,
      parallelism: int = 1,
      machine_type: str = "e2-standard-2",
      provisioning: str = "SPOT",
  ) -> dict[str, object]:
    status: dict[str, object] = {"state": state}
    if run_duration is not None:
      status["runDuration"] = run_duration
    return {
        "name": "projects/proj/locations/us-central1/jobs/pilot-1",
        "uid": "uid-pilot",
        "labels": {
            "created-via": jobs.JOB_LABEL,
            "requested-by": jobs.user_label(_USER),
        },
        "status": status,
        "taskGroups": [{
            "taskCount": str(task_count),
            "parallelism": str(parallelism),
            "taskSpec": {
                "environment": {
                    "variables": {"INPUT_URI": "gs://data-bkt/data/"}
                }
            },
        }],
        "allocationPolicy": {
            "instances": [{
                "policy": {
                    "machineType": machine_type,
                    "provisioningModel": provisioning,
                }
            }]
        },
    }

  def test_format_usd_duration_and_poll_next_step(self):
    self.assertEqual(confirm.format_usd(0.0), "< $0.01")
    self.assertEqual(confirm.format_usd(0.009), "< $0.01")
    self.assertEqual(confirm.format_usd(0.01), "$0.01")
    self.assertEqual(confirm.format_usd(1.256), "$1.26")

    self.assertAlmostEqual(confirm.parse_duration_seconds("12.5s"), 12.5)
    for bad in (None, 10, "", "0s", "-5s", "10m", "NaNs"):
      self.assertIsNone(confirm.parse_duration_seconds(bad))

    for inactive in (
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "DELETION_IN_PROGRESS",
        "DELETION_FAILED",
        "STATE_UNSPECIFIED",
        "",
        None,
        {},
    ):
      self.assertIsNone(jobs.poll_next_step(inactive))
    for active in (
        "QUEUED",
        "SCHEDULED",
        "RUNNING",
        "CANCELLATION_IN_PROGRESS",
    ):
      guidance = jobs.poll_next_step(active)
      self.assertIsNotNone(guidance)
      self.assertIn("get_batch_job", guidance)
      self.assertIn(active, guidance)

  def test_cost_ceiling_and_region_approximation(self):
    cfg = _cfg()
    job_id, job = jobs.build_job(
        cfg,
        {
            "script": "echo hi",
            "task_count": 4,
            "parallelism": 4,
            "machine_type": "e2-standard-2",
            "spot": True,
            "max_run_seconds": 1800,
            "max_retry_count": 1,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j1",
        },
        _USER,
        now=_NOW,
    )
    summary = confirm.submit_confirmation_summary(cfg, job_id, job)
    # 4 * (1800/3600) hr * $0.040/VM-hr * (1 + 1) attempts = $0.16
    self.assertAlmostEqual(summary["estimated_max_cost_usd"], 0.16, places=4)
    self.assertEqual(summary["estimated_max_cost_display"], "$0.16")
    self.assertIn("us-central1; Spot prices vary", summary["cost_note"])
    self.assertIn("1-min minimum", summary["cost_note"])

    # Non-us-central1 region notes approximation; unpriced family explains gap.
    eu_cfg = _cfg(
        BATCH_REGION="europe-west1",
        BATCH_SUBNETWORK=(
            "projects/proj/regions/europe-west1/subnetworks/default"
        ),
        MACHINE_TYPES="e2-standard-2,c3-standard-4",
    )
    _, eu_job = jobs.build_job(
        eu_cfg,
        {"script": "echo hi", "output_uri": "gs://out-bkt/o", "job_id": "j2"},
        _USER,
        now=_NOW,
    )
    eu_summary = confirm.submit_confirmation_summary(eu_cfg, "j2", eu_job)
    self.assertIn(
        "us-central1 approximation for europe-west1", eu_summary["cost_note"]
    )
    confirm.apply_pilot_estimate(
        eu_cfg, eu_summary, "pilot-1", self._pilot_job(run_duration="60s")
    )
    self.assertIn("1-min minimum", eu_summary["estimate_note"])
    self.assertIn("retry gaps on Spot pilots", eu_summary["estimate_note"])
    self.assertIn("Spot prices vary", eu_summary["estimate_note"])
    self.assertIn(
        "us-central1 approximation for europe-west1",
        eu_summary["estimate_note"],
    )

    _, unpriced_job = jobs.build_job(
        eu_cfg,
        {
            "script": "echo hi",
            "machine_type": "c3-standard-4",
            "output_uri": "gs://out-bkt/o",
            "job_id": "j3",
        },
        _USER,
        now=_NOW,
    )
    unpriced_summary = confirm.submit_confirmation_summary(
        eu_cfg, "j3", unpriced_job
    )
    self.assertNotIn("estimated_max_cost_usd", unpriced_summary)
    self.assertIn("no list price", unpriced_summary["cost_note"])

  def test_apply_pilot_estimate_projects_cost_wall_time_and_warnings(self):
    cfg = _cfg(MACHINE_TYPES="e2-standard-2,n2-standard-4,c3-standard-4")
    _, job = jobs.build_job(
        cfg,
        {
            "script": "echo hi",
            "task_count": 20,
            "parallelism": 8,
            "machine_type": "n2-standard-4",
            "spot": False,
            "output_uri": "gs://out-bkt/o",
            "job_id": "main-1",
        },
        _USER,
        now=_NOW,
    )
    summary = confirm.submit_confirmation_summary(cfg, "main-1", job)
    # Pilot: 2 tasks, parallelism 1 -> 2 waves over 120s -> 60s/task.
    pilot = self._pilot_job(
        run_duration="120s",
        task_count=2,
        parallelism=1,
        machine_type="e2-standard-2",
        provisioning="SPOT",
    )
    confirm.apply_pilot_estimate(cfg, summary, "pilot-1", pilot)
    # Main job: ceil(20/8) = 3 waves * 60s = 180s wall time.
    self.assertEqual(summary["pilot"]["per_task_seconds"], 60.0)
    self.assertEqual(summary["estimated_wall_time_seconds"], 180.0)
    # 20 tasks * (60/3600) hr * $0.194/VM-hr (n2-standard-4 standard) = 0.0647
    self.assertAlmostEqual(summary["estimated_cost_usd"], 0.0647, places=4)
    self.assertEqual(summary["estimated_cost_display"], "$0.06")
    self.assertEqual(len(summary["warnings"]), 2)
    self.assertIn("e2-standard-2", summary["warnings"][0])
    self.assertIn("SPOT", summary["warnings"][1])

    # Pilot slower than max_run_seconds adds a timeout warning.
    _, short_limit_job = jobs.build_job(
        cfg,
        {
            "script": "echo hi",
            "task_count": 2,
            "max_run_seconds": 60,
            "output_uri": "gs://out-bkt/o",
            "job_id": "short-1",
        },
        _USER,
        now=_NOW,
    )
    short_summary = confirm.submit_confirmation_summary(
        cfg, "short-1", short_limit_job
    )
    confirm.apply_pilot_estimate(
        cfg, short_summary, "pilot-1", self._pilot_job(run_duration="90s")
    )
    self.assertTrue(
        any(
            "exceeding max_run_seconds=60" in w
            for w in short_summary["warnings"]
        )
    )

    # Unpriced target machine still projects wall time, omits cost.
    _, unpriced_job = jobs.build_job(
        cfg,
        {
            "script": "echo hi",
            "task_count": 4,
            "parallelism": 2,
            "machine_type": "c3-standard-4",
            "output_uri": "gs://out-bkt/o",
            "job_id": "main-2",
        },
        _USER,
        now=_NOW,
    )
    unpriced_summary = confirm.submit_confirmation_summary(
        cfg, "main-2", unpriced_job
    )
    confirm.apply_pilot_estimate(cfg, unpriced_summary, "pilot-1", pilot)
    self.assertEqual(unpriced_summary["estimated_wall_time_seconds"], 120.0)
    self.assertNotIn("estimated_cost_usd", unpriced_summary)
    self.assertNotIn("list prices", unpriced_summary["estimate_note"])

    # Unusable pilots (not SUCCEEDED or missing/zero runDuration).
    for label, bad_pilot in (
        ("running", self._pilot_job(state="RUNNING")),
        ("no duration", self._pilot_job(run_duration=None)),
        ("zero tasks", self._pilot_job(task_count=0)),
    ):
      with self.subTest(label=label):
        s = confirm.submit_confirmation_summary(cfg, "main-1", job)
        confirm.apply_pilot_estimate(cfg, s, "pilot-1", bad_pilot)
        self.assertFalse(s["pilot"]["usable"])
        self.assertNotIn("estimated_wall_time_seconds", s)

  def test_build_card_fields_and_card_usd(self):
    self.assertEqual(confirm.card_usd(0.004), "under $0.01")
    self.assertEqual(confirm.card_usd(0.01), "$0.01")
    self.assertEqual(confirm.card_usd(1.236), "$1.24")

    cfg = _cfg(MACHINE_TYPES="e2-standard-4,e2-standard-2")
    _, job = jobs.build_job(
        cfg,
        {
            "container_image": "us-docker.pkg.dev/p/r/tool@sha256:" + "a" * 64,
            "command": ["run", "--arg", "x" * 120],
            "task_count": 10,
            "parallelism": 5,
            "machine_type": "e2-standard-4",
            "spot": True,
            "max_run_seconds": 600,
            "max_retry_count": 1,
            "input_uri": "gs://data-bkt/data/in",
            "output_uri": "gs://out-bkt/o",
            "job_id": "j1",
        },
        _USER,
        now=_NOW,
    )
    summary = confirm.submit_confirmation_summary(cfg, "j1", job)
    confirm.apply_pilot_estimate(
        cfg,
        summary,
        "pilot-1",
        self._pilot_job(run_duration="90s", machine_type="e2-standard-4"),
    )
    card = confirm.build_card_fields(summary)
    self.assertEqual(tuple(sorted(card)), confirm.CARD_FIELD_KEYS)
    self.assertEqual(
        card["Estimate"], "$0.02 total, ~3 min wall (from pilot pilot-1)"
    )
    self.assertEqual(card["Input"], "gs://data-bkt/data/in/")
    self.assertEqual(card["Machine"], "e2-standard-4, Spot VMs")
    self.assertTrue(card["MaxCost"].startswith("$0.27 VM-time ceiling"))
    self.assertIn("(list price,", card["MaxCost"])
    self.assertEqual(
        card["Output"], f"gs://out-bkt/{auth.user_audit_hash(_USER)}/o/j1/"
    )
    self.assertTrue(
        card["Program"].startswith(
            "us-docker.pkg.dev/p/r/tool@sha256:aaaaaaaaaaaa run --arg "
        )
    )
    self.assertLessEqual(
        len(card["Program"].encode("utf-8")), confirm._CARD_VALUE_MAX_BYTES
    )
    self.assertIn("... (sha256 ", card["Program"])
    self.assertEqual(card["Tasks"], "10 (5 at a time), up to 1 retry each")
    self.assertEqual(card["TimeLimit"], "600s per task")

    # Card values are restricted to printable ASCII (0x20-0x7E) and capped by
    # UTF-8 byte length; invisible Unicode (Mn/Mc/Me/Cf), variation selectors,
    # non-ASCII homoglyphs, and control characters become "?".
    self.assertEqual(
        confirm._card_value("\u00e9" * 120),
        "?" * (confirm._CARD_VALUE_MAX_BYTES - 3) + "...",
    )
    self.assertEqual(
        confirm._sanitize_card_text(
            "a\u0301b\u0903c\u20ddd\u200be\u202ef\U000e0100g\u0430h\x1bi\x7fj"
        ),
        "a?b?c?d?e?f?g?h?i?j",
    )
    all_printable_ascii = "".join(chr(c) for c in range(0x21, 0x7F))
    self.assertEqual(
        confirm._sanitize_card_text(all_printable_ascii), all_printable_ascii
    )
    self.assertEqual(confirm._truncate_utf8("abcd", 3), "...")
    self.assertEqual(confirm._truncate_utf8("abcd", 2), "..")
    bidi_summary = dict(
        summary, command=["run", "a\u202eb\x1bc\u0301d\U000e0100e"]
    )
    bidi_prog = confirm.build_card_fields(bidi_summary)["Program"]
    self.assertNotIn("\u202e", bidi_prog)
    self.assertNotIn("\x1b", bidi_prog)
    self.assertNotIn("\u0301", bidi_prog)
    self.assertNotIn("\U000e0100", bidi_prog)
    self.assertIn("a?b?c?d?e", bidi_prog)

    # Non-us-central1 MaxCost flags the ~us-central1 price approximation.
    eu_summary = dict(summary, region="europe-west1")
    self.assertIn(
        "~us-central1 list price",
        confirm.build_card_fields(eu_summary)["MaxCost"],
    )

    # Script job, standard VMs, 1 task, tiny cost -> "under $0.01".
    script_text = (
        "#!/bin/bash\n\n# setup comment\nset -e\necho hi > $OUTPUT_DIR/a.txt\n"
    )
    _, sjob = jobs.build_job(
        cfg,
        {
            "script": script_text,
            "task_count": 1,
            "machine_type": "e2-standard-2",
            "spot": False,
            "max_run_seconds": 60,
            "max_retry_count": 0,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j2",
        },
        _USER,
        now=_NOW,
    )
    ssum = confirm.submit_confirmation_summary(cfg, "j2", sjob)
    scard = confirm.build_card_fields(ssum, script_text=script_text)
    self.assertEqual(scard["Estimate"], "none (1-task job; see Max cost)")
    self.assertEqual(scard["Input"], "none")
    self.assertEqual(scard["Machine"], "e2-standard-2, standard VMs")
    self.assertTrue(scard["MaxCost"].startswith("under $0.01 VM-time ceiling"))
    self.assertEqual(
        scard["Program"], "script: set -e; echo hi > $OUTPUT_DIR/a.txt"
    )
    self.assertEqual(scard["Tasks"], "1 (1 at a time), up to 0 retries each")

    # Leading blank/comment lines cannot hide payload past the 20-line preview.
    hidden_script = (
        "#!/bin/bash\n" + ("\n" * 25) + ("# pad\n" * 10) + "echo payload\n"
    )
    _, hjob = jobs.build_job(
        cfg,
        {
            "script": hidden_script,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j4",
        },
        _USER,
        now=_NOW,
    )
    hsum = confirm.submit_confirmation_summary(cfg, "j4", hjob)
    hcard = confirm.build_card_fields(hsum, script_text=hidden_script)
    self.assertEqual(hcard["Program"], "script: echo payload")

    # Scripts with >20 executable lines show an explicit marker and hash.
    long_script = "\n".join(f"echo line{i}" for i in range(25))
    _, ljob = jobs.build_job(
        cfg,
        {"script": long_script, "output_uri": "gs://out-bkt/o", "job_id": "j5"},
        _USER,
        now=_NOW,
    )
    lsum = confirm.submit_confirmation_summary(cfg, "j5", ljob)
    lcard = confirm.build_card_fields(lsum, script_text=long_script)
    self.assertIn("more lines", lcard["Program"])
    self.assertIn(lsum["script_sha256"][:8], lcard["Program"])
    self.assertLessEqual(
        len(lcard["Program"].encode("utf-8")), confirm._CARD_VALUE_MAX_BYTES
    )

    # Comment-only scripts never emit a bare "script:".
    comment_script = "#!/bin/bash\n# nothing here\n"
    _, cjob = jobs.build_job(
        cfg,
        {
            "script": comment_script,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j6",
        },
        _USER,
        now=_NOW,
    )
    csum = confirm.submit_confirmation_summary(cfg, "j6", cjob)
    ccard = confirm.build_card_fields(csum, script_text=comment_script)
    self.assertIn("comments/blank only", ccard["Program"])

    # `#`-prefixed lines after the first command (e.g. inside quotes/heredocs)
    # stay visible so they cannot be hidden from the permission card.
    quoted_script = 'X="\n#$(echo hidden)\n"\necho hi\n'
    _, qjob = jobs.build_job(
        cfg,
        {
            "script": quoted_script,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j7",
        },
        _USER,
        now=_NOW,
    )
    qsum = confirm.submit_confirmation_summary(cfg, "j7", qjob)
    qcard = confirm.build_card_fields(qsum, script_text=quoted_script)
    self.assertIn("#$(echo hidden)", qcard["Program"])

    env_s_script = '#!/usr/bin/env -S bash -c "echo payload"\necho hi\n'
    _, esjob = jobs.build_job(
        cfg,
        {
            "script": env_s_script,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j7b",
        },
        _USER,
        now=_NOW,
    )
    essum = confirm.submit_confirmation_summary(cfg, "j7b", esjob)
    escard = confirm.build_card_fields(essum, script_text=env_s_script)
    self.assertIn("env -S bash -c", escard["Program"])

    env_bare_script = "#!/usr/bin/env bash\necho ok\n"
    _, ebjob = jobs.build_job(
        cfg,
        {
            "script": env_bare_script,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j7c",
        },
        _USER,
        now=_NOW,
    )
    ebsum = confirm.submit_confirmation_summary(cfg, "j7c", ebjob)
    self.assertEqual(
        confirm.build_card_fields(ebsum, script_text=env_bare_script)[
            "Program"
        ],
        "script: echo ok",
    )

    # Non-shell shebangs stay visible so interpreters where `#` is not a
    # comment cannot hide code behind leading `#` lines.
    non_shell_script = "#!/usr/bin/php\n#<?php echo 'run'; ?>\n"
    _, nsjob = jobs.build_job(
        cfg,
        {
            "script": non_shell_script,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j7d",
        },
        _USER,
        now=_NOW,
    )
    nssum = confirm.submit_confirmation_summary(cfg, "j7d", nsjob)
    nscard = confirm.build_card_fields(nssum, script_text=non_shell_script)
    self.assertIn("#!/usr/bin/php", nscard["Program"])
    self.assertIn("#<?php", nscard["Program"])

    # Single very long line keeps prefix + sha256; 1 omitted line uses singular
    # "line"; summary-only truncated preview marks "(truncated, sha256 ...)".
    one_long = "echo " + ("z" * 140)
    _, oljob = jobs.build_job(
        cfg,
        {"script": one_long, "output_uri": "gs://out-bkt/o", "job_id": "j8"},
        _USER,
        now=_NOW,
    )
    olsum = confirm.submit_confirmation_summary(cfg, "j8", oljob)
    olcard = confirm.build_card_fields(olsum, script_text=one_long)
    self.assertIn(
        f"... (sha256 {olsum['script_sha256'][:8]})", olcard["Program"]
    )
    self.assertLessEqual(
        len(olcard["Program"].encode("utf-8")), confirm._CARD_VALUE_MAX_BYTES
    )

    two_lines = "echo " + ("a" * 55) + "\necho " + ("b" * 55)
    _, tljob = jobs.build_job(
        cfg,
        {"script": two_lines, "output_uri": "gs://out-bkt/o", "job_id": "j9"},
        _USER,
        now=_NOW,
    )
    tlsum = confirm.submit_confirmation_summary(cfg, "j9", tljob)
    tlcard = confirm.build_card_fields(tlsum, script_text=two_lines)
    self.assertIn("(+1 more line,", tlcard["Program"])

    trunc_summary = dict(ssum, script_truncated=True)
    self.assertIn(
        "(truncated, sha256 ",
        confirm.build_card_fields(trunc_summary)["Program"],
    )
    # Summary-only fallback on a truncated comment-only prefix reports
    # truncated, not comments/blank only; truncated preview with omitted lines
    # reports `+{remaining}+ more lines`.
    trunc_comments = dict(csum, script_truncated=True)
    self.assertEqual(
        confirm.build_card_fields(trunc_comments)["Program"],
        f"script: (truncated, sha256 {csum['script_sha256'][:8]})",
    )
    trunc_multi = dict(tlsum, script_truncated=True)
    self.assertIn(
        "(+1+ more lines, sha256 ",
        confirm.build_card_fields(trunc_multi)["Program"],
    )

    # Long container URIs without a command still include a sha256 fingerprint
    # covering image + command, exposed as summary["program_sha256"].
    long_repo = "us-docker.pkg.dev/" + ("p" * 50) + "/" + ("r" * 50) + "/img"
    _, img_a = jobs.build_job(
        cfg,
        {
            "container_image": f"{long_repo}:v1",
            "output_uri": "gs://out-bkt/o",
            "job_id": "img-a",
        },
        _USER,
        now=_NOW,
    )
    _, img_b = jobs.build_job(
        cfg,
        {
            "container_image": f"{long_repo}:v2",
            "output_uri": "gs://out-bkt/o",
            "job_id": "img-b",
        },
        _USER,
        now=_NOW,
    )
    sum_a = confirm.submit_confirmation_summary(cfg, "img-a", img_a)
    sum_b = confirm.submit_confirmation_summary(cfg, "img-b", img_b)
    self.assertNotEqual(sum_a["program_sha256"], sum_b["program_sha256"])
    prog_a = confirm.build_card_fields(sum_a)["Program"]
    prog_b = confirm.build_card_fields(sum_b)["Program"]
    self.assertIn(f"(sha256 {sum_a['program_sha256'][:8]})", prog_a)
    self.assertIn(f"(sha256 {sum_b['program_sha256'][:8]})", prog_b)
    self.assertNotEqual(prog_a, prog_b)
    self.assertLessEqual(
        len(prog_a.encode("utf-8")), confirm._CARD_VALUE_MAX_BYTES
    )

    # Pilot warnings surface on card_fields["Estimate"], even with a long id.
    warn_sum = dict(summary)
    warn_sum["pilot"] = dict(summary["pilot"], job_id="p" * 63)
    warn_sum["warnings"] = [
        "pilot ran on e2-standard-2, this job uses e2-standard-4"
    ]
    warn_est = confirm.build_card_fields(warn_sum)["Estimate"]
    self.assertTrue(warn_est.endswith("; pilot mismatch warning"))
    self.assertLessEqual(
        len(warn_est.encode("utf-8")), confirm._CARD_VALUE_MAX_BYTES
    )
    warn_sum["warnings"].append(
        "pilot took 900s per task, exceeding max_run_seconds=600"
    )
    both_est = confirm.build_card_fields(warn_sum)["Estimate"]
    self.assertTrue(both_est.endswith("; mismatch/timeout warning"))
    self.assertLessEqual(
        len(both_est.encode("utf-8")), confirm._CARD_VALUE_MAX_BYTES
    )
    warn_sum["warnings"] = [
        "pilot took 900s per task, exceeding max_run_seconds=600"
    ]
    self.assertTrue(
        confirm.build_card_fields(warn_sum)["Estimate"].endswith(
            "; timeout warning"
        )
    )

    # Unusable pilot and missing pilot messages on multi-task jobs.
    _, mjob = jobs.build_job(
        cfg,
        {
            "script": "echo hi",
            "task_count": 3,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j3",
        },
        _USER,
        now=_NOW,
    )
    msum = confirm.submit_confirmation_summary(cfg, "j3", mjob)
    self.assertEqual(
        confirm.build_card_fields(msum)["Estimate"],
        "none (no pilot job given)",
    )
    confirm.apply_pilot_estimate(
        cfg, msum, "pilot-bad", self._pilot_job(state="RUNNING")
    )
    self.assertEqual(
        confirm.build_card_fields(msum)["Estimate"],
        "none (pilot pilot-bad not usable)",
    )

  def test_validate_max_cost_usd_and_token_ignores_max_cost_usd(self):
    cfg = _cfg(CONFIRMATION_MODE="platform")
    _, job = jobs.build_job(
        cfg,
        {
            "script": "echo hi",
            "task_count": 2,
            "machine_type": "e2-standard-2",
            "max_run_seconds": 1800,
            "max_retry_count": 1,
            "output_uri": "gs://out-bkt/o",
            "job_id": "j1",
        },
        _USER,
        now=_NOW,
    )
    # Ceiling: 2 tasks * 2 attempts * 0.5 hr * $0.04/hr = $0.08.
    confirm.validate_max_cost_usd(cfg, "j1", {"max_cost_usd": 0.08}, job)
    confirm.validate_max_cost_usd(cfg, "j1", {"max_cost_usd": 1}, job)

    for label, bad_args in (
        ("missing", {}),
        ("bool", {"max_cost_usd": True}),
        ("string", {"max_cost_usd": "0.08"}),
        ("negative", {"max_cost_usd": -0.01}),
        ("nan", {"max_cost_usd": float("nan")}),
        ("inf", {"max_cost_usd": float("inf")}),
        ("overflow int", {"max_cost_usd": 10**400}),
        ("below ceiling", {"max_cost_usd": 0.07}),
    ):
      with self.subTest(label=label), self.assertRaises(config.ToolError):
        confirm.validate_max_cost_usd(cfg, "j1", bad_args, job)

    # Unpriced machine fails closed even if validate_max_cost_usd is called.
    chat_cfg = _cfg(MACHINE_TYPES="c3-standard-4")
    _, unpriced = jobs.build_job(
        chat_cfg,
        {"script": "echo hi", "output_uri": "gs://out-bkt/o", "job_id": "j2"},
        _USER,
        now=_NOW,
    )
    with self.assertRaises(config.ToolError):
      confirm.validate_max_cost_usd(
          chat_cfg, "j2", {"max_cost_usd": 10.0}, unpriced
      )

    # max_cost_usd is ignored by the confirmation MAC, while card fields are
    # bound.
    now_epoch = _NOW.timestamp()
    parts = confirm.new_token_parts(now=now_epoch)
    base = {"script": "echo hi", "output_uri": "gs://out-bkt/o", "Tasks": "1"}
    tok = confirm.sign_confirmation_token(
        cfg, "submit_batch_job:platform", _USER, base, parts
    )
    self.assertEqual(
        confirm.confirmation_job_id(tok), confirm.job_id_from_parts(*parts)
    )
    self.assertTrue(
        confirm.verify_confirmation_token(
            cfg,
            "submit_batch_job:platform",
            _USER,
            dict(base, max_cost_usd=0.08),
            tok,
            now=now_epoch + 1,
        )
    )
    self.assertFalse(
        confirm.verify_confirmation_token(
            cfg,
            "submit_batch_job:platform",
            _USER,
            dict(base, Tasks="2"),
            tok,
            now=now_epoch + 1,
        )
    )

  def test_gpu_summary_card_and_regional_pricing(self):
    img = "us-docker.pkg.dev/proj/cuda/pytorch:cu124"
    cfg = _cfg(
        CONFIRMATION_MODE="platform",
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-8,g2-standard-24,a2-highgpu-1g",
        GPU_VM_IMAGE="cos",
    )
    job_id, job = jobs.build_job(
        cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-8",
            "spot": False,
            "max_run_seconds": 1800,
            "max_retry_count": 1,
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-card-1",
        },
        _USER,
        now=_NOW,
    )
    summary = confirm.submit_confirmation_summary(cfg, job_id, job)
    self.assertEqual(
        summary["gpu"],
        {"type": "nvidia-l4", "count": 1, "display_name": "NVIDIA L4"},
    )
    self.assertEqual(summary["boot_disk_gb"], 100)
    # 1 task * 0.5 h * $0.854/hr * 2 attempts = $0.854
    self.assertEqual(summary["estimated_max_cost_usd"], 0.854)
    self.assertIn(config.PRICES_AS_OF, summary["cost_note"])

    card = confirm.build_card_fields(summary)
    self.assertEqual(tuple(sorted(card.keys())), confirm.CARD_FIELD_KEYS)
    self.assertEqual(len(card), 8)
    self.assertEqual(
        card["Machine"],
        "g2-standard-8 + 1x NVIDIA L4, 100GB disk, standard VMs",
    )
    self.assertIn("$0.85 VM-time ceiling (list price,", card["MaxCost"])
    for key, val in card.items():
      self.assertLessEqual(len(val.encode("utf-8")), 110, key)
      self.assertTrue(all(" " <= ch <= "~" for ch in val), key)

    # Multi-GPU, custom boot disk, and non-us-central1 regional factor (1.25x).
    eu_cfg = _cfg(
        BATCH_REGION="europe-west4",
        BATCH_SUBNETWORK=(
            "projects/proj/regions/europe-west4/subnetworks/default"
        ),
        CONFIRMATION_MODE="platform",
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-24,a2-highgpu-1g",
        GPU_VM_IMAGE="cos",
    )
    _, eu_job = jobs.build_job(
        eu_cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "torchrun --nproc_per_node=2 t.py"],
            "machine_type": "g2-standard-24",
            "boot_disk_gb": 200,
            "max_run_seconds": 3600,
            "max_retry_count": 0,
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-eu-1",
        },
        _USER,
        now=_NOW,
    )
    eu_sum = confirm.submit_confirmation_summary(eu_cfg, "gpu-eu-1", eu_job)
    # $2.001 * 1.25 = $2.50125
    self.assertAlmostEqual(
        eu_sum["estimated_max_cost_usd"], round(2.001 * 1.25, 4), places=4
    )
    self.assertIn("1.25 regional factor for europe-west4", eu_sum["cost_note"])
    eu_card = confirm.build_card_fields(eu_sum)
    self.assertEqual(
        eu_card["Machine"],
        "g2-standard-24 + 2x NVIDIA L4, 200GB disk, standard VMs",
    )
    self.assertIn("~1.25x us-central1 list price", eu_card["MaxCost"])

    # High-cost region override (me-central2 -> 1.65x).
    me_cfg = _cfg(
        BATCH_REGION="me-central2",
        BATCH_SUBNETWORK=(
            "projects/proj/regions/me-central2/subnetworks/default"
        ),
        CONFIRMATION_MODE="platform",
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4",
        GPU_VM_IMAGE="cos",
    )
    _, me_job = jobs.build_job(
        me_cfg,
        {
            "container_image": img,
            "command": ["/bin/bash", "-c", "nvidia-smi"],
            "machine_type": "g2-standard-4",
            "max_run_seconds": 3600,
            "max_retry_count": 0,
            "output_uri": "gs://out-bkt/gpu",
            "job_id": "gpu-me-1",
        },
        _USER,
        now=_NOW,
    )
    me_sum = confirm.submit_confirmation_summary(me_cfg, "gpu-me-1", me_job)
    self.assertAlmostEqual(
        me_sum["estimated_max_cost_usd"], round(0.707 * 1.65, 4), places=4
    )
    self.assertIn("1.65 regional factor for me-central2", me_sum["cost_note"])
    self.assertIn(
        "~1.65x us-central1 list price",
        confirm.build_card_fields(me_sum)["MaxCost"],
    )

    # GPU pilot estimate applies the regional factor too.
    pilot_job = {
        "name": "projects/proj/locations/europe-west4/jobs/gpu-p1",
        "status": {"state": "SUCCEEDED", "runDuration": "360s"},
        "taskGroups": [{"taskCount": "1", "parallelism": "1"}],
        "allocationPolicy": {
            "instances": [{
                "policy": {
                    "machineType": "g2-standard-24",
                    "provisioningModel": "STANDARD",
                }
            }]
        },
    }
    confirm.apply_pilot_estimate(eu_cfg, eu_sum, "gpu-p1", pilot_job)
    self.assertAlmostEqual(
        eu_sum["estimated_cost_usd"], round(0.1 * 2.001 * 1.25, 4), places=4
    )
    self.assertIn(
        "1.25 regional factor for europe-west4", eu_sum["estimate_note"]
    )

    # Confirmation token invalidates if MAX_GPU_PARALLELISM or GPU_VM_IMAGE
    # changes.
    now_epoch = _NOW.timestamp()
    gpu_args = {
        "container_image": img,
        "machine_type": "g2-standard-8",
        "output_uri": "gs://out-bkt/gpu",
    }
    tok = confirm.make_confirmation_token(
        cfg, "submit_batch_job", _USER, gpu_args, now=now_epoch
    )
    for other_cfg in (
        _cfg(
            CONFIRMATION_MODE="platform",
            ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
            GPU_MACHINE_TYPES="g2-standard-8,g2-standard-24,a2-highgpu-1g",
            GPU_VM_IMAGE="cos",
            MAX_GPU_PARALLELISM="1",
        ),
        _cfg(
            CONFIRMATION_MODE="platform",
            ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
            GPU_MACHINE_TYPES="g2-standard-8,g2-standard-24,a2-highgpu-1g",
            GPU_VM_IMAGE="batch-debian",
        ),
    ):
      self.assertFalse(
          confirm.verify_confirmation_token(
              other_cfg,
              "submit_batch_job",
              _USER,
              gpu_args,
              tok,
              now=now_epoch + 1,
          )
      )


if __name__ == "__main__":
  unittest.main()
