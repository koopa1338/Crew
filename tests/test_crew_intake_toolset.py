#!/usr/bin/env python3
"""crew_plan / crew_proof_check live in toolset `crew_intake`; role profiles disable it and defer cold kanban tools."""
import os
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import module_env  # noqa: E402
module_env.pin(globals())
import crew_lineup  # noqa: E402
import crew_tools  # noqa: E402


def conf(role):
    return (REPO / "templates" / "profiles" / role / "settings.conf").read_text(encoding="utf-8")


def lst(text, key):
    m = re.search(r"^%s = \[([^\]]*)\]" % re.escape(key), text, re.M)
    return [t.strip() for t in m.group(1).split(",") if t.strip()]


class Ctx:
    def __init__(self):
        self.reg = {}

    def register_tool(self, name, toolset, **kw):
        self.reg[name] = toolset


class IntakeToolset(unittest.TestCase):
    def test_registration_toolsets(self):
        c = Ctx()
        crew_tools.register_tools(c)
        self.assertEqual({n for n, t in c.reg.items() if t == "crew_intake"}, {"crew_plan", "crew_proof_check"})
        for n in ("crew_verdict", "crew_progress", "crew_lesson", "crew_diagnose"):
            self.assertEqual(c.reg[n], "crew")

    def test_worker_content_verifier_disable_intake(self):
        for r in ("worker", "content", "verifier"):
            self.assertIn("crew_intake", lst(conf(r), "agent.disabled_toolsets"), r)
            self.assertNotIn("crew_intake", lst(conf(r), "platform_toolsets.cli"), r)

    def test_coordinator_keeps_intake(self):
        t = conf("coordinator")
        self.assertIn("crew_intake", lst(t, "platform_toolsets.cli"))
        self.assertNotIn("crew_intake", lst(t, "agent.disabled_toolsets"))

    def _role(self, **kw):
        r = {"name": "crew-x", "tools": ["terminal", "file", "web", "kanban", "crew"], "inherit": {}}
        r.update(kw)
        return r

    def test_lineup_role_keeps_intake_disabled_even_if_asked(self):
        r = self._role()
        r["tools"] = r["tools"] + ["crew_intake"]
        text = crew_lineup._patch_settings(conf("worker"), r, "worker", {})
        self.assertIn("crew_intake", lst(text, "agent.disabled_toolsets"))

    def test_lineup_validation_refuses_intake(self):
        self.assertEqual(crew_lineup.INTAKE_ONLY_TOOLSETS, ("crew_intake",))
        self.assertNotIn("crew_intake", crew_lineup.DEFAULT_TOOLSETS)
        self.assertNotIn("crew_intake", crew_lineup.FORCED_TOOLSETS)


class Deferral(unittest.TestCase):
    EAGER = {"kanban_show", "kanban_comment", "kanban_complete", "kanban_block", "kanban_heartbeat", "kanban_request_review"}

    def test_defer_lists(self):
        for r in ("worker", "content", "verifier"):
            d = set(lst(conf(r), "tools.tool_search.defer"))
            self.assertFalse(d & self.EAGER, r)
            self.assertIn("kanban_create", d)
            self.assertIn("computer_use", d)  # Hermes default list kept
        self.assertNotIn("kanban_request_changes", lst(conf("verifier"), "tools.tool_search.defer"))
        self.assertIn("kanban_request_changes", lst(conf("worker"), "tools.tool_search.defer"))
        self.assertNotIn("tool_search.defer", conf("coordinator"))

    def test_the_bridge_is_switched_on_where_tools_are_deferred(self):
        # a bare role profile is created with tools.tool_search.enabled off, which never activates the bridge
        for r in ("worker", "content", "verifier"):
            self.assertIn("\ntools.tool_search.enabled = on\n", conf(r), r)

    def test_tool_search_not_turned_off(self):
        for r in ("worker", "content", "verifier"):
            self.assertNotRegex(conf(r), r"tool_search\.enabled\s*=\s*off")


if __name__ == "__main__":
    unittest.main()
