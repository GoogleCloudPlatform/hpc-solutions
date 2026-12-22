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

"""Unit tests for csw_batch_mcp.config."""

from __future__ import annotations

import dataclasses
import unittest

from csw_batch_mcp import config

_ENV = {
    "BATCH_PROJECT": "proj",
    "JOB_SERVICE_ACCOUNT": "job@proj.iam.gserviceaccount.com",
    "ALLOWED_BUCKETS": "data-bkt/data/,gs://out-bkt",
    "ALLOWED_CLIENT_IDS": "client-1",
    "ALLOWED_USERS": "a@example.com",
    "BATCH_NETWORK": "projects/proj/global/networks/default",
    "BATCH_SUBNETWORK": "projects/proj/regions/us-central1/subnetworks/default",
}


class ParseGcsPrefixTest(unittest.TestCase):

  def test_valid(self):
    self.assertEqual(
        config.parse_gcs_prefix("gs://out-bkt/runs/batch", "f"),
        ("out-bkt", "runs/batch/"),
    )
    self.assertEqual(
        config.parse_gcs_prefix("gs://out-bkt", "f"),
        ("out-bkt", ""),
    )
    self.assertEqual(
        config.parse_gcs_prefix("gs://out-bkt//a//b/", "f"),
        ("out-bkt", "a/b/"),
    )
    # Exactly 1024 characters is accepted.
    max_uri = "gs://out-bkt/" + "a" * (1024 - len("gs://out-bkt/"))
    self.assertEqual(len(max_uri), 1024)
    self.assertEqual(
        config.parse_gcs_prefix(max_uri, "f"),
        ("out-bkt", "a" * (1024 - len("gs://out-bkt/")) + "/"),
    )

  def test_rejects(self):
    for uri in [
        "s3://x/y",
        "gs://UPPER/x",
        "gs://a/x",
        "gs://a..b/x",
        "gs://bkt/a/../b",
        "gs://bkt/a/./b",
        "gs://bkt/a*",
        "gs://bkt/a?b",
        "gs://bkt/a\tb",
        "gs://bkt/a\x00b",
        "gs://bkt/a\x1bb",
        "gs://bkt/a\x7fb",
        "gs://bkt/a\x85b",
        "gs://bkt/a\u202eb",
        "gs://bkt/" + "a" * (1025 - len("gs://bkt/")),
        7,
        None,
    ]:
      with self.subTest(uri=uri), self.assertRaises(config.ToolError):
        config.parse_gcs_prefix(uri, "f")


class ConfigTest(unittest.TestCase):

  def _cfg(self, **overrides: str) -> config.Config:
    env = dict(_ENV)
    env.update(overrides)
    return config.Config.from_env(env)

  def test_is_frozen_with_tuple_fields(self):
    cfg = self._cfg()
    self.assertIsInstance(cfg.allowed_client_ids, tuple)
    self.assertIsInstance(cfg.allowed_users, tuple)
    self.assertIsInstance(cfg.allowed_domains, tuple)
    self.assertIsInstance(cfg.allowed_groups, tuple)
    self.assertIsInstance(cfg.allowed_locations, tuple)
    self.assertIsInstance(cfg.allowed_image_prefixes, tuple)
    self.assertIsInstance(cfg.machine_types, tuple)
    with self.assertRaises(dataclasses.FrozenInstanceError):
      cfg.project = "other"  # type: ignore[misc]

  def test_reads_allowlists(self):
    cfg = self._cfg(
        ALLOWED_USERS=" A@example.com, b@example.org ",
        ALLOWED_DOMAINS="@corp.example,@",
    )
    self.assertEqual(cfg.allowed_users, ("a@example.com", "b@example.org"))
    self.assertEqual(cfg.allowed_domains, ("corp.example",))

  def test_defaults(self):
    cfg = self._cfg()
    self.assertEqual(cfg.project, "proj")
    self.assertEqual(cfg.region, "us-central1")
    self.assertEqual(cfg.max_tasks, 64)
    self.assertEqual(cfg.max_parallelism, 16)
    self.assertEqual(cfg.max_run_seconds, 3600)
    self.assertFalse(cfg.read_only_tools)
    self.assertFalse(cfg.allow_external_ip)
    self.assertEqual(cfg.machine_types[0], "e2-standard-2")

  def test_strips_and_parses(self):
    cfg = self._cfg(
        BATCH_PROJECT=" proj ",
        READ_ONLY_TOOLS=" TRUE ",
        ALLOWED_BUCKETS="gs://a-bkt/runs/x, b-bkt",
        ALLOWED_IMAGE_PREFIXES=" us-docker.pkg.dev/p/r ",
        MAX_TASKS=" 8 ",
        MAX_PARALLELISM=" 4 ",
        MAX_RUN_SECONDS=" 600 ",
    )
    self.assertEqual(cfg.project, "proj")
    self.assertTrue(cfg.read_only_tools)
    self.assertEqual(
        cfg.allowed_locations, (("a-bkt", "runs/x/"), ("b-bkt", ""))
    )
    self.assertEqual(cfg.allowed_image_prefixes, ("us-docker.pkg.dev/p/r",))
    self.assertEqual(cfg.max_tasks, 8)
    self.assertEqual(cfg.max_parallelism, 4)
    self.assertEqual(cfg.max_run_seconds, 600)
    self.assertEqual(self._cfg(MAX_RUN_SECONDS="60").max_run_seconds, 60)

  def test_network_variants(self):
    # Domain-scoped project ID.
    cfg = self._cfg(
        BATCH_PROJECT="example.com:my-proj",
        BATCH_NETWORK="projects/example.com:my-proj/global/networks/default",
        BATCH_SUBNETWORK=(
            "projects/example.com:my-proj/regions/us-central1/"
            "subnetworks/default"
        ),
    )
    self.assertEqual(cfg.project, "example.com:my-proj")

    # Shared VPC (host project differs from BATCH_PROJECT).
    shared = self._cfg(
        BATCH_NETWORK="projects/shared-vpc-host/global/networks/hpc-net",
        BATCH_SUBNETWORK=(
            "projects/shared-vpc-host/regions/us-central1/subnetworks/hpc-sub"
        ),
    )
    self.assertIn("shared-vpc-host", shared.network)

    # Short Compute Engine relative paths without projects/<proj>/.
    short = self._cfg(
        BATCH_NETWORK="global/networks/default",
        BATCH_SUBNETWORK="regions/us-central1/subnetworks/default",
    )
    self.assertEqual(short.network, "global/networks/default")

  def test_external_ip_allows_omitting_network(self):
    cfg = self._cfg(
        ALLOW_EXTERNAL_IP="true",
        BATCH_NETWORK="",
        BATCH_SUBNETWORK="",
    )
    self.assertTrue(cfg.allow_external_ip)
    self.assertEqual(cfg.network, "")
    self.assertEqual(cfg.subnetwork, "")

  def test_domains_alone_are_enough(self):
    cfg = self._cfg(ALLOWED_USERS="", ALLOWED_DOMAINS="corp.example")
    self.assertEqual(cfg.allowed_domains, ("corp.example",))

  def test_allowed_groups_alone_and_deduped(self):
    cfg = self._cfg(
        ALLOWED_USERS="",
        ALLOWED_DOMAINS="",
        ALLOWED_GROUPS=(
            " HPC-Users@Corp.Example , hpc@example.com ,"
            " hpc-users@corp.example "
        ),
    )
    self.assertEqual(
        cfg.allowed_groups,
        ("hpc-users@corp.example", "hpc@example.com"),
    )

  def test_confirmation_settings_and_key_redaction(self):
    default_cfg = self._cfg()
    self.assertTrue(default_cfg.require_confirmation)
    self.assertTrue(default_cfg.allow_scripts)
    self.assertEqual(default_cfg.confirmation_mode, "chat")
    self.assertFalse(default_cfg.confirmation_key_configured)
    self.assertEqual(len(default_cfg.confirmation_key), 32)
    self.assertFalse(self._cfg(ALLOW_SCRIPTS="false").allow_scripts)
    self.assertFalse(
        self._cfg(
            ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/"
        ).allow_scripts
    )
    self.assertTrue(
        self._cfg(
            ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
            ALLOW_SCRIPTS="true",
        ).allow_scripts
    )

    # Batch CLH rejects GCS volume subdirectories with spaces or leading '-'.
    for bad_uri in (
        "gs://bkt/my dir/sub",
        "gs://bkt/-leading-hyphen/sub",
        "gs://bkt/sub$name",
    ):
      with self.subTest(bad_uri=bad_uri), self.assertRaises(config.ToolError):
        config.parse_gcs_prefix(bad_uri, "output_uri")

    keyed = self._cfg(CONFIRMATION_KEY="super-secret-confirmation-key-99\n")
    self.assertTrue(keyed.confirmation_key_configured)
    self.assertEqual(
        keyed.confirmation_key, b"super-secret-confirmation-key-99"
    )
    self.assertNotIn("super-secret", repr(keyed))

    for bad_env in (
        {"CONFIRMATION_MODE": "other"},
        {"CONFIRMATION_MODE": ""},
        {"CONFIRMATION_MODE": "platform", "REQUIRE_CONFIRMATION": "false"},
        {"CONFIRMATION_KEY": "too-short"},
        {"CONFIRMATION_KEY": "aaaaaaaa\nbbbbbbbb"},
    ):
      with self.subTest(bad_env=bad_env), self.assertRaises(ValueError):
        self._cfg(**bad_env)

  def test_fails_closed(self):
    for name, overrides in [
        ("region with newline", {"BATCH_REGION": "us-central1\nx"}),
        ("empty region fails closed", {"BATCH_REGION": ""}),
        ("no project", {"BATCH_PROJECT": " "}),
        ("bad project with slash", {"BATCH_PROJECT": "proj/other"}),
        ("bad project with dotdot", {"BATCH_PROJECT": "proj..other"}),
        ("bad project uppercase", {"BATCH_PROJECT": "MyProject"}),
        ("no job account", {"JOB_SERVICE_ACCOUNT": ""}),
        ("bad job account", {"JOB_SERVICE_ACCOUNT": "not-an-email"}),
        ("bad region", {"BATCH_REGION": "us central1"}),
        ("no clients", {"ALLOWED_CLIENT_IDS": ""}),
        ("blank clients", {"ALLOWED_CLIENT_IDS": " , "}),
        ("client id with space", {"ALLOWED_CLIENT_IDS": "client 1"}),
        ("client id with control char", {"ALLOWED_CLIENT_IDS": "client\x001"}),
        ("no allowlists", {"ALLOWED_USERS": ""}),
        ("bad user email", {"ALLOWED_USERS": "alice"}),
        (
            "only a blank domain",
            {"ALLOWED_USERS": "", "ALLOWED_DOMAINS": "@"},
        ),
        (
            "bad domain with slash",
            {"ALLOWED_USERS": "", "ALLOWED_DOMAINS": "corp.example/path"},
        ),
        (
            "blank groups alone",
            {"ALLOWED_USERS": "", "ALLOWED_GROUPS": " , "},
        ),
        ("bad group email", {"ALLOWED_GROUPS": "not-an-email"}),
        ("group with slash", {"ALLOWED_GROUPS": "a/b@example.com"}),
        ("group with quote", {"ALLOWED_GROUPS": "a'b@example.com"}),
        ("group with ampersand", {"ALLOWED_GROUPS": "a&b@example.com"}),
        ("group with equals", {"ALLOWED_GROUPS": "a=b@example.com"}),
        ("no buckets", {"ALLOWED_BUCKETS": ""}),
        ("bad bucket", {"ALLOWED_BUCKETS": "gs://UPPER"}),
        ("image prefix with space", {"ALLOWED_IMAGE_PREFIXES": "gcr.io/a b"}),
        (
            "image prefix with control char",
            {"ALLOWED_IMAGE_PREFIXES": "gcr.io/a\x00b"},
        ),
        (
            "image prefix with traversal",
            {"ALLOWED_IMAGE_PREFIXES": "gcr.io/a/../b"},
        ),
        ("read only typo", {"READ_ONLY_TOOLS": "yes"}),
        ("non-int cap", {"MAX_TASKS": "lots"}),
        ("signed cap", {"MAX_TASKS": "+5"}),
        ("underscore cap", {"MAX_TASKS": "1_000"}),
        ("empty cap fails closed", {"MAX_TASKS": ""}),
        ("zero cap", {"MAX_PARALLELISM": "0"}),
        ("short run", {"MAX_RUN_SECONDS": "59"}),
        ("no machine types", {"MACHINE_TYPES": " , "}),
        ("gpu machine type", {"MACHINE_TYPES": "a2-highgpu-1g"}),
        ("g2 gpu standard machine type", {"MACHINE_TYPES": "g2-standard-4"}),
        ("arm64 t2a machine type", {"MACHINE_TYPES": "t2a-standard-4"}),
        ("arm64 c4a machine type", {"MACHINE_TYPES": "c4a-standard-4"}),
        ("custom machine type", {"MACHINE_TYPES": "n2-custom-4-8192"}),
        ("allow external ip typo", {"ALLOW_EXTERNAL_IP": "yes"}),
        (
            "no network when external ip disallowed",
            {"BATCH_NETWORK": "", "BATCH_SUBNETWORK": ""},
        ),
        (
            "network without subnetwork (external ip disallowed)",
            {"BATCH_SUBNETWORK": ""},
        ),
        (
            "subnetwork without network (external ip disallowed)",
            {"BATCH_NETWORK": ""},
        ),
        (
            "network without subnetwork (external ip allowed)",
            {"ALLOW_EXTERNAL_IP": "true", "BATCH_SUBNETWORK": ""},
        ),
        (
            "subnetwork without network (external ip allowed)",
            {"ALLOW_EXTERNAL_IP": "true", "BATCH_NETWORK": ""},
        ),
        ("bare network name", {"BATCH_NETWORK": "default"}),
        (
            "swapped network and subnetwork",
            {
                "BATCH_NETWORK": (
                    "projects/proj/regions/us-central1/subnetworks/default"
                ),
                "BATCH_SUBNETWORK": "projects/proj/global/networks/default",
            },
        ),
        (
            "subnetwork in wrong region",
            {
                "BATCH_SUBNETWORK": (
                    "projects/proj/regions/europe-west1/subnetworks/default"
                )
            },
        ),
        (
            "network with dotdot project",
            {"BATCH_NETWORK": "projects/p..q/global/networks/default"},
        ),
        (
            "network with traversal",
            {"BATCH_NETWORK": "projects/proj/../networks/default"},
        ),
        (
            "network with empty segment",
            {"BATCH_NETWORK": "projects//global/networks/default"},
        ),
        (
            "network with leading slash",
            {"BATCH_NETWORK": "/projects/proj/global/networks/default"},
        ),
        (
            "platform mode with unpriced machine type",
            {
                "CONFIRMATION_MODE": "platform",
                "MACHINE_TYPES": "e2-standard-2,c3-standard-4",
            },
        ),
        (
            "subnetwork with whitespace",
            {"BATCH_SUBNETWORK": "projects/proj/regions/us-central1/sub net"},
        ),
    ]:
      with self.subTest(name), self.assertRaises(ValueError):
        self._cfg(**overrides)

    # Platform mode allows priced standard sizes beyond the explicit table.
    plat = self._cfg(
        CONFIRMATION_MODE="platform",
        MACHINE_TYPES="e2-standard-32,c2d-standard-8",
    )
    self.assertEqual(plat.confirmation_mode, "platform")
    self.assertEqual(plat.machine_types, ("e2-standard-32", "c2d-standard-8"))
    self.assertEqual(
        config.machine_hourly_rates("e2-standard-32"), (0.643, 1.072)
    )
    self.assertEqual(
        config.machine_hourly_rates("c2d-standard-4"), (0.088, 0.182)
    )
    self.assertIsNone(config.machine_hourly_rates("c3-standard-4"))


if __name__ == "__main__":
  unittest.main()
