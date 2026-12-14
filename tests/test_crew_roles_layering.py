#!/usr/bin/env python3
"""roles_defaults() layers the shipped roles.json under the profile copy.

install.py copied roles.json into the profile once, so every key added to the
shipped file later (usage_governor, allowance_pool, failure_policy,
fallback_blocklist, model_ceiling) stayed invisible on existing installs while
tests ran with an empty HERMES_HOME and never saw it. These tests seed a
profile copy the way real installs have it: old keys only.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))
os.environ.setdefault("HERMES_BIN", "/bin/false")
_HOME = tempfile.mkdtemp(prefix="crew-roles-layering-")
import module_env  # noqa: E402

module_env.pin(globals(), HERMES_HOME=_HOME)

import crew_card  # noqa: E402
import crew_usage  # noqa: E402

with open(REPO / "roles" / "roles.json", encoding="utf-8") as fh:
    SHIPPED = json.load(fh)
# The shipped file carries no provider-specific data any more (no usage governor, pools or blocklist): the layering
# mechanism is exercised against a fixture package whose roles.json has them, with a neutral provider.
SHIPPED.update({
    "usage_governor": {"adapter": "acme-meter", "provider": "acme", "credential": "acme_key",
                       "endpoint": "https://meter.example/v1/usage", "rolling_warn": 70, "rolling_hold": 90},
    "allowance_pool": {"acme": {"_default": "paid", "free": ["acme-free-1"]}},
    "fallback_blocklist": {"worker": [{"provider": "acme", "model": "acme-broken-1", "why": "fixture"}]},
})

PROFILE_ROLES = [
    {"name": "coordinator", "kind": "coordinator", "purpose": "plans"},
    {"name": "auditor", "kind": "writer", "task_class": "review", "purpose": "finds holes"},
    {"name": "verifier", "kind": "verifier", "task_class": "review", "purpose": "checks"},
]


def _shipped_pool_example():
    pools = SHIPPED["allowance_pool"]
    for provider, mapping in pools.items():
        for pool, models in mapping.items():
            if pool != "_default" and models:
                return provider, models[0], pool
    raise AssertionError("shipped allowance_pool names no model")


class RolesLayeringTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="crew-roles-layering-home-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self._old_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = self.home
        self.addCleanup(self._restore_home)
        pkg = os.path.join(self.home, "pkg")
        os.makedirs(os.path.join(pkg, "roles"))
        os.makedirs(os.path.join(pkg, "scripts"))
        with open(os.path.join(pkg, "roles", "roles.json"), "w", encoding="utf-8") as fh:
            json.dump(SHIPPED, fh)
        p = mock.patch.object(crew_card, "__file__", os.path.join(pkg, "scripts", "crew_card.py"))
        p.start()
        self.addCleanup(p.stop)

    def _restore_home(self):
        if self._old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._old_home

    def _write_profile(self, data):
        d = os.path.join(self.home, "roles", "crew")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "roles.json")
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(data, str):
                fh.write(data)
            else:
                json.dump(data, fh)
        return path

    def test_profile_without_new_keys_sees_shipped_values(self):
        self._write_profile({"roles": PROFILE_ROLES, "budget_floor_tokens": 777})
        merged = crew_card.roles_defaults()
        for key in ("usage_governor", "allowance_pool", "failure_policy",
                    "fallback_blocklist", "model_ceiling"):
            self.assertEqual(SHIPPED[key], merged[key], key)
        self.assertEqual(777, merged["budget_floor_tokens"])
        provider, model, pool = _shipped_pool_example()
        self.assertEqual(pool, crew_card.allowance_pool(provider, model))
        self.assertEqual(SHIPPED["failure_policy"]["blocker_words"],
                         crew_card.failure_policy()["blocker_words"])
        blocked = SHIPPED["fallback_blocklist"]["worker"][0]
        self.assertTrue(crew_card.is_fallback_blocked("worker", blocked.get("provider", ""),
                                                      blocked["model"]))

    def test_profile_inner_override_keeps_shipped_siblings(self):
        self._write_profile({
            "usage_governor": {"rolling_warn": 99},
            "failure_policy": {"escalation_repeats": 7},
        })
        merged = crew_card.roles_defaults()
        self.assertEqual(99, merged["usage_governor"]["rolling_warn"])
        self.assertEqual(SHIPPED["usage_governor"]["adapter"], merged["usage_governor"]["adapter"])
        self.assertEqual(SHIPPED["usage_governor"]["endpoint"], merged["usage_governor"]["endpoint"])
        self.assertEqual(7, merged["failure_policy"]["escalation_repeats"])
        self.assertEqual(SHIPPED["failure_policy"]["blocker_words"],
                         merged["failure_policy"]["blocker_words"])
        settings = crew_usage.load_settings()
        self.assertEqual(SHIPPED["usage_governor"]["adapter"], settings["adapter"])
        self.assertEqual(99, settings["rolling_warn"])

    def test_profile_roles_and_lineup_win(self):
        self._write_profile({"roles": PROFILE_ROLES, "lineup": "mine"})
        merged = crew_card.roles_defaults()
        self.assertEqual(PROFILE_ROLES, merged["roles"])
        self.assertEqual("mine", merged["lineup"])
        self.assertEqual(("coordinator", "auditor", "verifier"), crew_card.all_roles())

    def test_roles_fall_back_to_shipped_when_profile_lacks_them(self):
        self._write_profile({"budget_floor_tokens": 5})
        merged = crew_card.roles_defaults()
        self.assertEqual(SHIPPED["roles"], merged["roles"])
        self.assertEqual(("worker", "content"), crew_card.writer_roles())
        self.assertNotIn("lineup", merged)

    def test_invalid_profile_file_falls_back_to_shipped_only(self):
        self._write_profile("{ this is not json")
        merged = crew_card.roles_defaults()
        self.assertEqual(SHIPPED, merged)
        self.assertEqual(SHIPPED["usage_governor"]["adapter"],
                         crew_usage.load_settings()["adapter"])

    def test_non_dict_profile_file_falls_back_to_shipped_only(self):
        self._write_profile("[1, 2, 3]")
        self.assertEqual(SHIPPED, crew_card.roles_defaults())

    def test_no_shipped_file_reads_profile_only(self):
        profile = {"usage_governor": {"adapter": "custom-adapter"}, "budget_floor_tokens": 42}
        self._write_profile(profile)
        fake_file = os.path.join(self.home, "nowhere", "scripts", "crew_card.py")
        with mock.patch.object(crew_card, "__file__", fake_file):
            self.assertEqual(profile, crew_card.roles_defaults())

    def test_no_files_at_all_reads_empty(self):
        fake_file = os.path.join(self.home, "nowhere", "scripts", "crew_card.py")
        with mock.patch.object(crew_card, "__file__", fake_file):
            self.assertEqual({}, crew_card.roles_defaults())

    def test_load_settings_gets_shipped_adapter_under_old_profile_copy(self):
        self._write_profile({
            "roles": PROFILE_ROLES,
            "budget_floor_tokens": 120000,
            "default_budget_tokens": 1500000,
            "max_consecutive_failures": 5,
            "max_window_failures": 8,
            "failure_window_calls": 25,
            "prompt_budget_tokens": 40000,
        })
        settings = crew_usage.load_settings()
        self.assertEqual(SHIPPED["usage_governor"]["adapter"], settings["adapter"])
        self.assertTrue(settings["adapter"])
        self.assertEqual(SHIPPED["usage_governor"]["endpoint"], settings["endpoint"])

    def test_profile_non_dict_value_wins_over_shipped_dict(self):
        self._write_profile({"usage_governor": "off", "model_ceiling": {"worker": "cheap"}})
        merged = crew_card.roles_defaults()
        self.assertEqual("off", merged["usage_governor"])
        self.assertEqual({"worker": "cheap"}, crew_card.model_ceiling())


if __name__ == "__main__":
    unittest.main()
