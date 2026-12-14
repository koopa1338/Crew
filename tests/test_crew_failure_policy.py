#!/usr/bin/env python3
"""Unit tests for the failure policy (P9/P1/P3/P4) and the per-role fallback sanity (P2).

The policy words, the repeat count, the per-kind actions, the fallback blocklist and the model
ceiling are data in roles.json now, so the tests prove both halves: the shipped data reproduces the
old behaviour, and editing the data (or the crew.failure_policy.* settings) changes it.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

_TMP = tempfile.mkdtemp(prefix="crew-failure-policy-")
_DB = os.path.join(_TMP, "kanban.db")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import module_env  # noqa: E402  - import-time env pins, undone when the module ends (issue #15)

module_env.pin(globals(), KANBAN_DB=_DB)
os.environ.pop("CREW_PROFILE_PREFIX", None)

import crew_card  # noqa: E402
import crew_heal  # noqa: E402
import kernel_board as K  # noqa: E402

crew_heal.KANBAN_DB = _DB


def shipped_policy():
    with open(REPO / "roles" / "roles.json", encoding="utf-8") as fh:
        return json.load(fh)


def add_runs(conn, cid, rows):
    for status, error in rows:
        conn.execute(
            "insert into task_runs (task_id, profile, status, started_at, ended_at, "
            "outcome, error, summary, last_heartbeat_at) values (?,?,?,?,?,?,?,?,?)",
            (cid, "crew-worker", status, 100, 200, error, error, error, 200))
    conn.commit()


def set_error(conn, cid, text):
    if text is None:
        conn.execute("update tasks set last_failure_error = null where id = ?", (cid,))
    else:
        conn.execute("update tasks set last_failure_error = ? where id = ?", (text, cid))
    conn.commit()


class FailurePolicyDataTests(unittest.TestCase):
    def test_shipped_data_reproduces_the_old_blocker_words(self):
        self.assertEqual(crew_heal.BLOCKER_WORDS,
                         tuple(crew_card.failure_policy()["blocker_words"]))
        for text in ("quota exceeded", "HTTP 429", "403 forbidden", "invalid api key"):
            self.assertTrue(crew_heal.is_blocker(text), text)
        self.assertFalse(crew_heal.is_blocker("the file is moderate in size"))
        self.assertFalse(crew_heal.is_blocker("written by the author"))

    def test_the_shipped_words_cover_every_kind(self):
        policy = shipped_policy()["failure_policy"]
        self.assertEqual(2, policy["escalation_repeats"])
        self.assertEqual("block_owner", policy["actions"]["tool_error"])
        self.assertEqual("block_transient", policy["actions"]["timeout"])
        self.assertEqual("block_transient", policy["actions"]["spawn_failed"])
        for kind in ("thrash", "quota", "auth", "timeout", "spawn_failed", "tool_error", "proof_failed"):
            self.assertIn(kind, policy["wall_words"])

    def test_a_settings_override_replaces_one_key(self):
        with mock.patch.object(crew_card, "config_value",
                               side_effect=lambda key, **kw: "401,wobble" if key == "failure_policy.auth_words" else None):
            self.assertTrue(crew_heal.is_auth_error("wobble"))
            self.assertFalse(crew_heal.is_auth_error("invalid credential"))
        with mock.patch.object(crew_card, "config_value",
                               side_effect=lambda key, **kw: "3" if key == "failure_policy.escalation_repeats" else None):
            runs = [{"id": 9, "status": "timed_out", "outcome": "timed out", "error": "timed out", "summary": ""},
                    {"id": 8, "status": "timed_out", "outcome": "timed out", "error": "timed out", "summary": ""}]
            self.assertEqual([], crew_heal.repeat_chain("t_x", runs=runs))

    def test_a_blocklist_entry_without_a_provider_blocks_any_provider(self):
        with mock.patch.object(crew_card, "roles_defaults",
                               return_value={"fallback_blocklist": {"worker": [{"model": "m1", "why": "bad"}]}}):
            self.assertTrue(crew_card.is_fallback_blocked("worker", "any-provider", "m1"))
            self.assertTrue(crew_card.is_fallback_blocked("worker", "", "m1"))
            self.assertFalse(crew_card.is_fallback_blocked("verifier", "any-provider", "m1"))


class AuthLaneTests(unittest.TestCase):
    def setUp(self):
        self.kb, self.conn, self.db = K.open_board(_TMP)
        self.addCleanup(self.conn.close)
        self._patch = mock.patch.object(crew_heal, "KANBAN_DB", self.db)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def card(self, cid, error):
        set_error(self.conn, cid, error)
        row = self.conn.execute("select id, status, last_failure_error, assignee from tasks "
                                "where id = ?", (cid,)).fetchone()
        return {"id": row[0], "status": row[1], "last_failure_error": row[2], "assignee": row[3]}

    def test_a_401_blocks_for_the_owner_once_and_hides_the_secret(self):
        cid = K.add_card(self.conn, "ready")
        secret = "sk-live-secret-value-1234567890"
        got = crew_heal.heal_card(self.card(cid, "HTTP 401 Invalid credential api_key=%s" % secret), False)
        self.assertEqual("auth", got["class"])
        self.assertTrue(got["fixed"])
        task = self.kb.get_task(self.conn, cid)
        self.assertEqual("blocked", task.status)
        self.assertEqual("needs_input", task.block_kind)
        comments = self.kb.list_comments(self.conn, cid)
        self.assertEqual(1, len(comments))
        reason = str(self.conn.execute("select payload from task_events where task_id = ? and kind = 'blocked' "
                                       "order by id desc limit 1", (cid,)).fetchone()[0])
        self.assertIn("provider credential rejected", reason)
        self.assertNotIn(secret, reason)
        self.assertNotIn(secret, comments[0].body)
        again = crew_heal.heal_card(self.card(cid, "HTTP 401 Invalid credential api_key=%s" % secret), False)
        self.assertIsNone(again)
        self.assertEqual(1, len(self.kb.list_comments(self.conn, cid)))

    def test_a_quota_429_still_takes_the_dead_model_path(self):
        cid = K.add_card(self.conn, "ready")
        with mock.patch.object(crew_heal, "heal_dead_model",
                               return_value={"class": "dead_model", "card": cid, "action": "x", "fixed": False}) as dead:
            got = crew_heal.heal_card(self.card(cid, "HTTP 429 quota exceeded"), False)
        self.assertEqual("dead_model", got["class"])
        dead.assert_called_once()

    def test_no_router_pick_means_no_block_on_the_auth_lane(self):
        cid = K.add_card(self.conn, "ready")
        got = crew_heal.heal_card(self.card(cid, "credential pool: no available entries"), False)
        self.assertEqual("auth", got["class"])
        self.assertEqual("blocked", self.kb.get_task(self.conn, cid).status)


class RepeatHealTests(unittest.TestCase):
    def setUp(self):
        self.kb, self.conn, self.db = K.open_board(_TMP)
        self.addCleanup(self.conn.close)
        self._patch = mock.patch.object(crew_heal, "KANBAN_DB", self.db)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def ready(self, cid, runs):
        add_runs(self.conn, cid, runs)
        row = self.conn.execute("select id, status, last_failure_error, assignee from tasks "
                                "where id = ?", (cid,)).fetchone()
        return {"id": row[0], "status": row[1], "last_failure_error": row[2], "assignee": row[3]}

    def blocked_reason(self, cid):
        row = self.conn.execute("select payload from task_events where task_id = ? and kind = 'blocked' "
                                "order by id desc limit 1", (cid,)).fetchone()
        return json.loads(row[0]).get("reason", "") if row else ""

    def test_repeated_timeouts_block_transiently_and_say_what_to_change(self):
        cid = K.add_card(self.conn, "ready")
        got = crew_heal.heal_card(self.ready(cid, [("timed_out", "run timed out after 600s"),
                                                    ("timed_out", "run timed out after 600s")]), False)
        self.assertEqual("timeout", got["class"])
        task = self.kb.get_task(self.conn, cid)
        self.assertEqual(("blocked", "transient"), (task.status, task.block_kind))
        self.assertIn("max runtime", self.blocked_reason(cid))
        self.assertIsNone(crew_heal.heal_card(self.ready(cid, []), False))

    def test_repeated_tool_errors_block_for_the_owner_with_the_signature(self):
        cid = K.add_card(self.conn, "ready")
        got = crew_heal.heal_card(self.ready(cid, [("crashed", "TypeError: bad operand api_key=sk-hidden-123456789"),
                                                    ("crashed", "TypeError: bad operand api_key=sk-hidden-123456789")]), False)
        self.assertEqual("tool_error", got["class"])
        task = self.kb.get_task(self.conn, cid)
        self.assertEqual(("blocked", "needs_input"), (task.status, task.block_kind))
        self.assertIn("TypeError", self.blocked_reason(cid))
        self.assertNotIn("sk-hidden-123456789", self.blocked_reason(cid))

    def test_repeated_spawn_failures_block_transiently(self):
        cid = K.add_card(self.conn, "ready")
        got = crew_heal.heal_card(self.ready(cid, [("blocked", "python3: no such file or directory"),
                                                    ("blocked", "python3: no such file or directory")]), False)
        self.assertEqual("spawn_failed", got["class"])
        self.assertEqual("transient", self.kb.get_task(self.conn, cid).block_kind)

    def test_a_single_failure_is_left_to_the_coordinator(self):
        cid = K.add_card(self.conn, "ready")
        self.assertIsNone(crew_heal.heal_card(self.ready(cid, [("timed_out", "run timed out after 600s")]), False))
        self.assertEqual("ready", self.kb.get_task(self.conn, cid).status)

    def test_an_owner_parked_card_is_never_touched(self):
        cid = K.add_card(self.conn, "ready")
        self.conn.execute(
            "insert into task_events (task_id, run_id, kind, payload, created_at) values (?,?,?,?,?)",
            (cid, None, "blocked", json.dumps({"reason": crew_card.owner_stop_reason(cid)}), 300))
        self.conn.execute("update tasks set status = 'blocked' where id = ?", (cid,))
        self.conn.commit()
        got = crew_heal.heal_card(self.ready(cid, [("timed_out", "run timed out after 600s"),
                                                    ("timed_out", "run timed out after 600s")]), False)
        self.assertIsNone(got)

    def test_a_running_card_is_never_touched(self):
        cid = K.add_card(self.conn, "ready")
        self.conn.execute("update tasks set status = 'running' where id = ?", (cid,))
        self.conn.commit()
        got = crew_heal.heal_card(self.ready(cid, [("timed_out", "run timed out after 600s"),
                                                    ("timed_out", "run timed out after 600s")]), False)
        self.assertIsNone(got)

    def test_the_action_comes_from_data(self):
        cid = K.add_card(self.conn, "ready")
        with mock.patch.object(crew_card, "failure_policy",
                               return_value={"actions": {"timeout": "block_owner"},
                                             "escalation_repeats": 2,
                                             "blocker_words": list(crew_heal.BLOCKER_WORDS),
                                             "dead_model_words": ["quota", "rate", "429", "403"],
                                             "auth_words": list(crew_heal.AUTH_WORDS),
                                             "wall_words": {}}):
            got = crew_heal.heal_card(self.ready(cid, [("timed_out", "run timed out after 600s"),
                                                        ("timed_out", "run timed out after 600s")]), False)
        self.assertEqual("timeout", got["class"])
        self.assertEqual("needs_input", self.kb.get_task(self.conn, cid).block_kind)


class CeilingTests(unittest.TestCase):
    def contract(self, **kw):
        c = {"role": "worker", "goal": "g", "artifact": "a", "lands": "f.py", "audience": "me",
             "done_when": "done", "proof_cmd": "true", "model": "claude-opus-5-5",
             "provider": "anthropic"}
        c.update(kw)
        return c

    def test_no_ceiling_means_no_change(self):
        self.assertEqual("", crew_card.pin_ceiling_refusal("worker", "code", "strong"))
        self.assertEqual([], [g for g in crew_card.contract_gaps(self.contract()) if "ceiling" in g])

    def test_a_pin_above_the_ceiling_is_refused_and_names_it(self):
        with mock.patch.object(crew_card, "roles_defaults",
                               return_value={"model_ceiling": {"worker": "cheap"},
                                             "roles": shipped_policy()["roles"],
                                             "allowance_pool": {"anthropic": {"_default": "paid", "free": []}}}):
            refusal = crew_card.pin_ceiling_refusal("worker", "code", "strong")
            self.assertIn("worker", refusal)
            self.assertIn("cheap", refusal)
            gaps = crew_card.contract_gaps(self.contract())
            self.assertTrue(any("ceiling" in g for g in gaps), gaps)
            with mock.patch.object(crew_card, "_append_card_event", return_value=True) as event:
                crew_card.finish_card("t_x", self.contract(allow_expensive="foundation card"),
                                      "crew-worker", pick={"provider": "anthropic",
                                                           "model": "claude-opus-5-5",
                                                           "task_class": "code"})
            kinds = [call.args[1] for call in event.call_args_list]
            self.assertIn("expensive_pin", kinds)

    def test_an_allow_expensive_reason_lets_the_pin_stand(self):
        with mock.patch.object(crew_card, "roles_defaults",
                               return_value={"model_ceiling": {"worker": "cheap"},
                                             "roles": shipped_policy()["roles"],
                                             "allowance_pool": {"anthropic": {"_default": "paid", "free": []}}}):
            self.assertEqual("", crew_card.pin_ceiling_refusal("worker", "code", "strong",
                                                               "foundation card"))


class FallbackBlocklistTests(unittest.TestCase):
    def test_the_shipped_blocklist_is_empty(self):
        self.assertEqual({}, shipped_policy()["fallback_blocklist"])
        self.assertFalse(crew_card.is_fallback_blocked("worker", "anthropic", "claude-haiku-5-5"))

    def test_a_blocklist_entry_blocks_only_that_role_and_model(self):
        with mock.patch.object(crew_card, "roles_defaults", return_value={"fallback_blocklist": {
                "worker": [{"provider": "anthropic", "model": "claude-haiku-5-5", "why": "fixture"}]}}):
            self.assertTrue(crew_card.is_fallback_blocked("worker", "anthropic", "claude-haiku-5-5"))
            self.assertFalse(crew_card.is_fallback_blocked("verifier", "anthropic", "claude-haiku-5-5"))
            self.assertFalse(crew_card.is_fallback_blocked("worker", "anthropic", "claude-sonnet-5-5"))

    def test_an_empty_blocklist_changes_nothing(self):
        with mock.patch.object(crew_card, "roles_defaults", return_value={"fallback_blocklist": {}}):
            self.assertFalse(crew_card.is_fallback_blocked("worker", "anthropic", "claude-haiku-5-5"))


if __name__ == "__main__":
    unittest.main()
