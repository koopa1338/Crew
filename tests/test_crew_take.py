#!/usr/bin/env python3
"""Owner take/done: /crew-take parks a card for the owner and prints the human brief; /crew-done
runs the card's own proof and closes it on PASS, or on a recorded --override. Both are owner-only:
inside a card run (HERMES_KANBAN_TASK / CREW_COORDINATOR_TURN) they refuse, like adopt apply.
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
_TMP = tempfile.mkdtemp(prefix="crew-take-")
_DB = os.path.join(_TMP, "kanban.db")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import module_env  # noqa: E402

module_env.pin(globals(), KANBAN_DB=_DB)
module_env.pin(globals(), HERMES_KANBAN_DB=_DB)
os.environ.pop("CREW_PROFILE_PREFIX", None)

import crew_card  # noqa: E402
import crew_stop  # noqa: E402
import kernel_board as K  # noqa: E402


PASS_BODY = ("Role: worker\nCoordinator: owner/s\nBudget: 200000 tokens\nVerify: proof\n\n"
             "GOAL: ship it\nArtifact: a page\nLands at: /tmp/x\nFor: the owner\nConstraints: keep it small\n"
             "Done when: it answers\n\nproof command: true\n\n"
             "Worker notes:\ninternal hint only\n")
FAIL_BODY = PASS_BODY.replace("proof command: true", "proof command: false").replace("internal hint only\n", "")


def git(path, *args):
    subprocess.run(["git", "-C", path] + list(args), capture_output=True, text=True, timeout=30, check=True)


class TakeDoneCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.kb, self.conn, self.db = K.open_board(self.dir)
        self.addCleanup(self.conn.close)
        self.ws = tempfile.mkdtemp(prefix="crew-take-ws-", dir=self.dir)
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t.t")
        git(self.ws, "config", "user.name", "t")
        Path(self.ws, "tracked.txt").write_text("one\n")
        git(self.ws, "add", ".")
        git(self.ws, "commit", "-qm", "init")
        fake = K.kernel_cli(self.db)
        real_run = subprocess.run

        def routed(argv, **kw):
            return fake(argv, **kw) if "kanban" in list(argv) else real_run(argv, **kw)

        routed.calls = fake.calls
        for p in (mock.patch.object(crew_card.subprocess, "run", routed),
                  mock.patch.object(crew_stop, "KANBAN_DB", self.db)):
            p.start()
            self.addCleanup(p.stop)
        self.kanban_calls = fake.calls

    def card(self, body=PASS_BODY, status="ready", ws=True, title="take me"):
        cid = self.kb.create_task(self.conn, title=title, body=body, assignee="crew-worker",
                                  workspace_kind="worktree" if ws else "scratch",
                                  workspace_path=self.ws if ws else None)
        if status == "blocked":
            self.kb.block_task(self.conn, cid, reason="stuck", kind="needs_input")
        elif status == "running":
            self.kb.claim_task(self.conn, cid, claimer="crew-worker")
        crew_card.record_origin(cid, env={"origin": "", "session": "s"},
                                proof_cmd=crew_card.proof_cmd(body) or "")
        return cid

    def status(self, cid):
        row = self.conn.execute("select status from tasks where id = ?", (cid,)).fetchone()
        return row[0] if row else None

    def comments(self, cid):
        return [r[0] for r in self.conn.execute(
            "select body from task_comments where task_id = ? order by id", (cid,)).fetchall()]


class TakeTests(TakeDoneCase):
    def test_take_refuses_a_running_card_without_force(self):
        cid = self.card(status="running")
        out = crew_card.take_text(cid)
        self.assertIn("running", out)
        self.assertIn("--force", out)
        self.assertFalse(crew_card.taken_by_owner(self.db, cid))

    def test_take_marks_owner_park_and_resume_all_leaves_it(self):
        cid = self.card()
        out = crew_card.take_text(cid)
        self.assertIn("taken by owner", " ".join(
            str(r[0]) for r in self.conn.execute(
                "select payload from task_events where task_id = ? and kind in ('blocked','scheduled') order by id desc limit 1",
                (cid,)).fetchall()))
        self.assertTrue(crew_card.taken_by_owner(self.db, cid))
        self.assertTrue(crew_card.parked_by_owner(self.db, cid))
        self.assertIn("taken by the owner (crew-take)", self.comments(cid))
        resumed = crew_card.resume_text("all")
        self.assertNotIn("unblocked", resumed.lower())
        self.assertEqual("blocked", self.status(cid))
        entries = crew_card.resume_entries()
        self.assertTrue(any(e["id"] == cid and e["kind"] == "taken" for e in entries), entries)

    def test_brief_omits_worker_notes_and_includes_amendments_and_git_status(self):
        Path(self.ws, "dirty.txt").write_text("dirty work\n")
        cid = self.card()
        self.kb.add_comment(self.conn, cid, "owner", "amended scope: only the header")
        out = crew_card.take_text(cid)
        self.assertIn("Amendments:", out)
        self.assertIn("amended scope", out)
        self.assertIn("dirty.txt", out)
        self.assertNotIn("internal hint only", out)
        self.assertIn("Goal: ship it", out)
        self.assertIn("proof command: true", out)

    def test_take_refuses_done_cards(self):
        cid = self.card()
        self.kb.complete_task(self.conn, cid, summary="x", force=True)
        out = crew_card.take_text(cid)
        self.assertIn("done", out)


class DoneTests(TakeDoneCase):
    def test_done_pass_closes_a_crew_card(self):
        cid = self.card()
        crew_card.take_text(cid)
        rc, out = crew_card.done_text(cid)
        self.assertEqual(0, rc, out)
        self.assertEqual("done", self.status(cid))
        self.assertTrue(any(v.get("verdict") == "PASS" for v in crew_card.all_verdicts(cid)))

    def test_done_fail_refuses_and_prints_the_override_form(self):
        cid = self.card(body=FAIL_BODY)
        crew_card.take_text(cid)
        rc, out = crew_card.done_text(cid)
        self.assertEqual(1, rc)
        self.assertNotEqual("done", self.status(cid))
        self.assertIn("--override", out)

    def test_override_requires_a_reason_and_records_the_audit_comment(self):
        cid = self.card(body=FAIL_BODY)
        crew_card.take_text(cid)
        rc, out = crew_card.done_text(cid, override="short")
        self.assertEqual(4, rc)
        rc, out = crew_card.done_text(cid, override="proof is wrong on this box, owner checked manually")
        self.assertEqual(0, rc, out)
        self.assertEqual("done", self.status(cid))
        self.assertTrue(any(c.startswith("owner override:") and "proof was FAIL" in c
                            for c in self.comments(cid)))

    def test_done_refuses_a_card_not_taken_unless_overridden(self):
        cid = self.card()
        rc, out = crew_card.done_text(cid)
        self.assertEqual(4, rc)
        self.assertNotEqual("done", self.status(cid))

    def test_coordinator_audit_does_not_reopen_an_overridden_card(self):
        import crew_coordinator as cc
        cid = self.card(body=FAIL_BODY)
        crew_card.take_text(cid)
        rc, _out = crew_card.done_text(cid, override="owner checked by hand, closing anyway")
        self.assertEqual(0, rc)
        task = self.kb.get_task(self.conn, cid)
        ev = self.conn.execute("select id from task_events where task_id = ? and kind = 'completed' order by id desc limit 1",
                               (cid,)).fetchone()
        ctx = cc.Ctx(self.db, None, dry=False, decider=None, say=lambda *_: None)
        card = cc.get_card(ctx, cid)
        got = cc.audit_completion(ctx, card, {"id": ev[0]})
        self.assertEqual("owner_close", got.get("action"))
        self.assertEqual("done", self.kb.get_task(self.conn, cid).status)


class HeldTests(TakeDoneCase):
    def test_held_lists_governor_auth_and_crashed_dirty(self):
        gov = self.card(title="governor held")
        self.kb.schedule_task(self.conn, gov, reason="usage-hold until 2030-01-01 - x")
        auth = self.card(body=PASS_BODY, status="blocked", title="dead key")
        self.conn.execute("update tasks set last_failure_error = ? where id = ?",
                          ("HTTP 401 invalid credential", auth))
        self.conn.commit()
        crashed = self.card(title="crashed dirty")
        Path(self.ws, "dirty.txt").write_text("x\n")
        self.conn.execute("insert into task_runs (task_id, profile, status, outcome, started_at) values (?,?,?,?,?)",
                          (crashed, "crew-worker", "failed", "crashed", 1))
        self.conn.commit()
        text = crew_card.held_text()
        self.assertIn("held - you could take these", text)
        self.assertIn(gov, text)
        self.assertIn(auth, text)
        self.assertIn(crashed, text)
        self.assertIn("/crew-take %s" % gov, text)


class OwnerOnlyTests(TakeDoneCase):
    def test_agent_context_is_refused(self):
        cid = self.card()
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": cid}):
            self.assertIn("refused", crew_card.take_text(cid))
            rc, out = crew_card.done_text(cid)
            self.assertEqual(4, rc)
            self.assertIn("refused", out)


if __name__ == "__main__":
    unittest.main()
