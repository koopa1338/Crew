#!/usr/bin/env python3
"""/crew-boards, /crew-status --all and /crew-resume over throwaway boards.

Every board, projects.db and HERMES_HOME is a throwaway; the kernel's `hermes kanban unblock` is replaced by a
recorder that applies the status change to the board named by its --board, so a resume that reaches the wrong
board (or none) shows. No live board is read.
"""
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import crew_card  # noqa: E402
from test_crew_board_resolve import BODY, BoardCase  # noqa: E402

import importlib.util  # noqa: E402

PLAIN = "just a note, no contract in it"
OWNER_STOP = "stopped by owner (/crew-stop) - continue with /crew-unstuck %s"


class ResumeCase(BoardCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        fake = mock.patch.object(crew_card.subprocess, "run", side_effect=self.fake_hermes)
        fake.start()
        self.addCleanup(fake.stop)
        self.dbs = {"default": self.default_db, "alpha": self.alpha_db, "beta": self.beta_db}

    def fake_hermes(self, cmd, **_kw):
        argv = [str(a) for a in cmd]
        self.calls.append(argv)
        if "unblock" in argv:
            slug = argv[argv.index("--board") + 1] if "--board" in argv else "default"
            cid = argv[argv.index("unblock") + 1]
            conn = sqlite3_connect(self.dbs[slug])
            conn.execute("update tasks set status = 'ready' where id = ?", (cid,))
            conn.execute("insert into task_events (task_id, kind, payload) values (?, 'unblocked', '{}')", (cid,))
            conn.commit()
            conn.close()
        return subprocess.CompletedProcess(argv, 0, "unblocked", "")

    def event(self, db, cid, kind, payload):
        conn = sqlite3_connect(db)
        conn.execute("insert into task_events (task_id, kind, payload) values (?, ?, ?)",
                     (cid, kind, json.dumps(payload)))
        conn.commit()
        conn.close()

    def status(self, db, cid):
        conn = sqlite3_connect(db)
        row = conn.execute("select status from tasks where id = ?", (cid,)).fetchone()
        conn.close()
        return row[0]

    def seed(self):
        self.card(self.default_db, "t_run", "running")
        self.card(self.default_db, "t_note", "blocked", PLAIN)
        self.card(self.alpha_db, "t_park", "blocked")
        self.event(self.alpha_db, "t_park", "blocked", {"reason": OWNER_STOP % "t_park"})
        self.card(self.alpha_db, "t_ask", "blocked")
        self.event(self.alpha_db, "t_ask", "blocked", {"reason": "needs a decision"})
        self.event(self.alpha_db, "t_ask", "crew_decision", {"decision": "ask_owner", "question": "Which region?"})
        self.card(self.beta_db, "t_sched", "scheduled")
        self.event(self.beta_db, "t_sched", "scheduled", {"reason": OWNER_STOP % "t_sched"})
        self.card(self.beta_db, "t_stuck", "blocked")
        self.event(self.beta_db, "t_stuck", "blocked", {"reason": "proof command missing"})
        self.card(self.beta_db, "t_tri", "triage")
        self.card(self.beta_db, "t_plainbeta", "ready", PLAIN)


def sqlite3_connect(path):
    return sqlite3.connect(path)


class BoardsListTests(ResumeCase):
    def test_boards_lists_live_boards_with_counts_project_and_this_directory(self):
        self.seed()
        self.project("p1", self.proj, "alpha")
        report = crew_card.boards_report(cwd=self.proj)
        by = {b["slug"]: b for b in report["boards"]}
        self.assertEqual(["default", "alpha", "beta"], [b["slug"] for b in report["boards"]])
        self.assertEqual({"crew": {"running": 1}, "plain": 1}, by["default"]["counts"])
        self.assertEqual({"crew": {"blocked": 2}, "plain": 0}, by["alpha"]["counts"])
        self.assertEqual({"crew": {"scheduled": 1, "blocked": 1, "triage": 1}, "plain": 1}, by["beta"]["counts"])
        self.assertEqual("p1", by["alpha"]["project"])
        self.assertIsNone(by["beta"]["project"])
        self.assertEqual({"board": "alpha", "source": "project"},
                         {k: report["here"][k] for k in ("board", "source")})
        text = crew_card.boards_text(report)
        self.assertIn("this directory -> alpha (project)", text.splitlines()[-1])
        self.assertNotIn("gone", text)

    def test_the_cli_prints_json_and_the_plugin_command_prints_the_text(self):
        self.seed()
        with mock.patch("builtins.print") as out:
            self.assertEqual(0, crew_card.run_command(mock.Mock(cmd="boards", json=True)))
        doc = json.loads(out.call_args[0][0])
        self.assertEqual(["default", "alpha", "beta"], [b["slug"] for b in doc["boards"]])
        plug = load_plugin()
        text = plug._option_handler("overview")("")
        self.assertIn("alpha", text)
        self.assertIn("this directory -> default (current)", text)
        self.assertEqual("Usage: /crew-boards", plug._option_handler("overview")("x"))


def load_plugin():
    spec = importlib.util.spec_from_file_location("crew_plugin_boards", str(REPO / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StatusTests(ResumeCase):
    def test_status_all_groups_by_board_and_a_single_board_stays_alone(self):
        self.seed()
        text = crew_card.status_text(all_boards=True)
        self.assertEqual(["== default ==", "== alpha ==", "== beta =="],
                         [ln for ln in text.splitlines() if ln.startswith("== ")])
        head, alpha, beta = text.split("== ")[1:]
        self.assertIn("t_run", head)
        self.assertNotIn("t_note", head)
        self.assertIn("t_ask", alpha)
        self.assertIn("Which region?", alpha)
        self.assertNotIn("t_run", alpha)
        self.assertIn("t_tri", beta)
        self.assertNotIn("== ", crew_card.status_text(board="alpha"))
        self.assertNotIn("t_run", crew_card.status_text(board="alpha"))
        self.assertEqual("no such board: gone", crew_card.status_text(board="gone"))

    def test_status_default_is_the_resolved_board_not_current(self):
        self.seed()
        self.project("p1", self.proj, "beta")
        with mock.patch.object(crew_card.os, "getcwd", return_value=self.proj):
            text = crew_card.status_text()
        self.assertIn("t_tri", text)
        self.assertNotIn("t_run", text)

    def test_the_plugin_command_takes_board_and_all(self):
        self.seed()
        handler = load_plugin()._option_handler("status")
        self.assertIn("== alpha ==", handler("--all"))
        self.assertIn("t_ask", handler("--board alpha"))
        self.assertTrue(handler("--bogus").startswith("Usage: /crew-status"))


class ResumeListTests(ResumeCase):
    def test_the_list_classifies_parked_blocked_and_needs_you_across_boards(self):
        self.seed()
        entries = {e["id"]: e for e in crew_card.resume_entries()}
        self.assertEqual({"t_park", "t_ask", "t_sched", "t_stuck", "t_tri"}, set(entries))
        self.assertEqual("parked", entries["t_park"]["kind"])
        self.assertEqual("parked", entries["t_sched"]["kind"])
        self.assertEqual("alpha", entries["t_park"]["board"])
        self.assertEqual("needs-you", entries["t_ask"]["kind"])
        self.assertEqual("Which region?", entries["t_ask"]["ask"])
        self.assertEqual("blocked", entries["t_stuck"]["kind"])
        self.assertIn("proof command missing", entries["t_stuck"]["why"])
        self.assertEqual("needs-you", entries["t_tri"]["kind"])
        self.assertEqual("/crew-resume t_park", entries["t_park"]["command"])

    def test_the_list_text_has_one_line_per_card_and_no_plain_card(self):
        self.seed()
        lines = crew_card.resume_text().splitlines()
        self.assertEqual("resumable cards: 5", lines[0])
        self.assertEqual(5, len(lines) - 1)
        self.assertFalse([ln for ln in lines if "t_note" in ln or "t_plainbeta" in ln])
        park = [ln for ln in lines if "t_park" in ln][0]
        for part in ("alpha", "blocked", "stopped by owner", "/crew-resume t_park"):
            self.assertIn(part, park)
        self.assertEqual(["alpha  t_ask"], [ln[:12] for ln in lines if "t_ask" in ln])
        self.assertEqual(3, len(crew_card.resume_text(board="beta").splitlines()) - 1)

    def test_an_empty_board_says_so(self):
        self.assertEqual("nothing to resume", crew_card.resume_text())


class ResumeActionTests(ResumeCase):
    def test_resume_by_id_reaches_a_card_on_a_board_that_is_not_the_current_one(self):
        self.seed()
        out = crew_card.resume_text("t_park")
        self.assertIn("t_park: blocked -> ready", out)
        self.assertEqual("ready", self.status(self.alpha_db, "t_park"))
        boards = [c[c.index("--board") + 1] for c in self.calls if "unblock" in c]
        self.assertEqual(["alpha"], boards)
        self.assertEqual("blocked", self.status(self.alpha_db, "t_ask"))

    def test_resume_by_id_follows_a_scheduled_park_and_refuses_a_plain_card(self):
        self.seed()
        self.assertIn("t_sched: scheduled -> ready", crew_card.resume_text("t_sched"))
        self.assertIn("is not a crew card", crew_card.resume_text("t_note"))
        self.assertEqual("blocked", self.status(self.default_db, "t_note"))
        self.assertIn("no such card", crew_card.resume_text("t_nope"))

    def test_resume_by_id_with_a_board_flag_looks_only_there(self):
        self.seed()
        self.assertIn("no such card", crew_card.resume_text("t_park", board="beta"))
        self.assertEqual("blocked", self.status(self.alpha_db, "t_park"))
        self.assertIn("t_park: blocked -> ready", crew_card.resume_text("t_park", board="alpha"))

    def test_resume_all_resumes_what_the_owner_parked_and_skips_the_rest(self):
        self.seed()
        out = crew_card.resume_text("all")
        self.assertEqual("ready", self.status(self.alpha_db, "t_park"))
        self.assertEqual("ready", self.status(self.beta_db, "t_sched"))
        self.assertEqual("blocked", self.status(self.alpha_db, "t_ask"))
        self.assertEqual("blocked", self.status(self.beta_db, "t_stuck"))
        self.assertEqual("triage", self.status(self.beta_db, "t_tri"))
        self.assertEqual(2, len([c for c in self.calls if "unblock" in c]))
        self.assertIn("needs you: alpha  t_ask", out)
        self.assertIn("Which region?", out)
        self.assertIn("needs you: beta  t_tri", out)
        self.assertIn("not touched (not parked by you): beta  t_stuck", out)

    def test_dry_run_changes_nothing_for_an_id_and_for_all(self):
        self.seed()
        before = {(s, c): self.status(db, c) for s, db, c in
                  (("alpha", self.alpha_db, "t_park"), ("beta", self.beta_db, "t_sched"),
                   ("alpha", self.alpha_db, "t_ask"))}
        one = crew_card.resume_text("t_park", dry_run=True)
        everything = crew_card.resume_text("all", dry_run=True)
        self.assertIn("dry run", one)
        self.assertIn("alpha  t_park: blocked -> would go back in the queue", everything)
        self.assertIn("beta  t_sched: scheduled -> would go back in the queue", everything)
        self.assertEqual([], self.calls)
        self.assertEqual(before, {(s, c): self.status(db, c) for s, db, c in
                                  (("alpha", self.alpha_db, "t_park"), ("beta", self.beta_db, "t_sched"),
                                   ("alpha", self.alpha_db, "t_ask"))})

    def test_the_plugin_command_parses_target_board_and_dry_run(self):
        self.seed()
        handler = load_plugin()._option_handler("resume")
        self.assertIn("resumable cards: 5", handler(""))
        self.assertIn("dry run", handler("t_park --dry-run"))
        self.assertEqual("blocked", self.status(self.alpha_db, "t_park"))
        self.assertIn("no such card", handler("--board beta t_park"))
        self.assertEqual("no such board: nope", handler("all --board nope"))
        self.assertTrue(handler("a b").startswith("Usage: /crew-resume"))
        self.assertIn("t_park: blocked -> ready", handler("t_park"))

    def test_unstuck_finds_the_card_on_any_board(self):
        self.seed()
        ok, text = crew_card.unstuck_card("t_stuck")
        self.assertTrue(ok, text)
        self.assertEqual("ready", self.status(self.beta_db, "t_stuck"))


class ParkAfterAskTests(ResumeCase):
    def park(self, db, cid, kind="scheduled"):
        conn = sqlite3_connect(db)
        conn.execute("update tasks set status = ? where id = ?", ("scheduled" if kind == "scheduled" else "blocked", cid))
        conn.commit()
        conn.close()
        self.event(db, cid, kind, {"reason": OWNER_STOP % cid})

    def asked(self, db, cid):
        self.card(db, cid, "blocked")
        self.event(db, cid, "blocked", {"reason": "needs a decision"})
        self.event(db, cid, "crew_decision", {"decision": "ask_owner", "question": "Which region?"})

    def test_a_question_parked_by_stop_is_needs_you_and_resume_all_leaves_it(self):
        self.asked(self.alpha_db, "t_q")
        self.park(self.alpha_db, "t_q")
        self.card(self.beta_db, "t_p", "running")
        self.park(self.beta_db, "t_p", "blocked")
        entries = {e["id"]: e for e in crew_card.resume_entries()}
        self.assertEqual("needs-you", entries["t_q"]["kind"])
        self.assertEqual("Which region?", entries["t_q"]["ask"])
        self.assertEqual("parked", entries["t_p"]["kind"])
        out = crew_card.resume_text("all")
        self.assertEqual("scheduled", self.status(self.alpha_db, "t_q"))
        self.assertEqual("ready", self.status(self.beta_db, "t_p"))
        self.assertEqual([["beta"]], [[c[c.index("--board") + 1]] for c in self.calls if "unblock" in c])
        self.assertIn("needs you: alpha  t_q", out)
        self.assertIn("Which region?", out)

    def test_a_park_on_top_of_a_plain_block_is_not_resumed_by_all(self):
        self.card(self.alpha_db, "t_b", "blocked")
        self.event(self.alpha_db, "t_b", "blocked", {"reason": "proof command missing"})
        self.park(self.alpha_db, "t_b")
        entry = crew_card.resume_entries()[0]
        self.assertEqual(("needs-you", ""), (entry["kind"], entry["ask"]))
        self.assertIn("proof command missing", entry["why"])
        crew_card.resume_text("all")
        self.assertEqual("scheduled", self.status(self.alpha_db, "t_b"))
        self.assertEqual([], self.calls)

    def test_an_open_proof_question_counts_as_the_owners(self):
        self.card(self.alpha_db, "t_pr", "running")
        self.event(self.alpha_db, "t_pr", "crew_decision",
                   {"decision": "ask_owner", "proof_ask": {"kind": "rescope", "proposed": "pytest -q"}})
        self.event(self.alpha_db, "t_pr", "claimed", {})
        self.park(self.alpha_db, "t_pr", "blocked")
        entry = crew_card.resume_entries()[0]
        self.assertEqual("needs-you", entry["kind"])
        self.assertIn("pytest -q", entry["ask"])
        self.event(self.alpha_db, "t_pr", "proof_confirm", {"by": "owner", "proof_cmd": "pytest -q"})
        self.assertEqual("parked", crew_card.resume_entries()[0]["kind"])

    def test_an_answered_question_then_a_park_resumes(self):
        self.asked(self.alpha_db, "t_q")
        self.event(self.alpha_db, "t_q", "unblocked", {})
        self.event(self.alpha_db, "t_q", "claimed", {})
        self.park(self.alpha_db, "t_q", "blocked")
        self.assertEqual("parked", crew_card.resume_entries()[0]["kind"])
        crew_card.resume_text("all")
        self.assertEqual("ready", self.status(self.alpha_db, "t_q"))

    def test_an_unreadable_board_is_skipped_not_fatal(self):
        self.asked(self.beta_db, "t_q")
        with open(self.alpha_db, "wb") as fh:
            fh.write(b"not a sqlite file" * 64)
        self.assertEqual(["t_q"], [e["id"] for e in crew_card.resume_entries()])


class PinnedReadTests(ResumeCase):
    def test_status_all_and_another_board_are_refused_under_a_pin(self):
        self.seed()
        os.environ["HERMES_KANBAN_DB"] = self.alpha_db
        for text in (crew_card.status_text(all_boards=True), crew_card.status_text(board="beta"),
                     crew_card.resume_text(), crew_card.resume_text("all"), crew_card.resume_text(board="beta")):
            self.assertTrue(text.startswith("refused:"), text)
            self.assertIn("pinned", text)
        self.assertNotIn("== ", crew_card.status_text(board="alpha"))
        self.assertIn("t_ask", crew_card.status_text(board="alpha"))
        self.assertIn("t_ask", crew_card.status_text())
        self.assertEqual([], self.calls)


CLOSEOUT = "Role: coordinator\nClose-out: mechanical\nGOAL: close the plan\nproof command: true\n"
BODY_PLAIN_CONTRACT = "Role: worker\nGOAL: g\nproof command: true\n"


class WaitingCloseoutTests(ResumeCase):
    """closeout_waiting: a plan's mechanical close-out the coordinator loop waits with is queued, not the owner's."""

    def setUp(self):
        super().setUp()
        self.db = self.alpha_db
        conn = sqlite3_connect(self.db)
        conn.execute("create table if not exists task_links (parent_id text, child_id text)")
        conn.commit()
        conn.close()
        self.card(self.db, "t_kid1", "running")
        self.card(self.db, "t_kid2", "done")
        self.closeout("t_co")

    def closeout(self, cid, status="blocked", body=CLOSEOUT, decision="closeout_wait"):
        self.card(self.db, cid, status, body)
        conn = sqlite3_connect(self.db)
        for kid in ("t_kid1", "t_kid2"):
            conn.execute("insert into task_links values (?, ?)", (kid, cid))
        conn.commit()
        conn.close()
        self.event(self.db, cid, "blocked", {"reason": "waiting for children"})
        if decision:
            self.event(self.db, cid, "crew_decision", {"decision": decision})

    def waiting(self, cid):
        return crew_card.closeout_waiting(self.db, cid)

    def test_open_parents_are_listed_and_done_ones_are_not(self):
        self.assertEqual(["t_kid1"], self.waiting("t_co"))

    def test_every_parent_ended_gives_an_empty_list(self):
        conn = sqlite3_connect(self.db)
        conn.execute("update tasks set status = 'done' where id = 't_kid1'")
        conn.commit()
        conn.close()
        self.assertEqual([], self.waiting("t_co"))

    def test_an_ask_owner_decision_is_not_waiting(self):
        self.event(self.db, "t_co", "crew_decision", {"decision": "ask_owner", "question": "Which?"})
        self.assertIsNone(self.waiting("t_co"))

    def test_a_card_that_is_not_a_mechanical_closeout_is_not_waiting(self):
        self.closeout("t_plain", body=BODY_PLAIN_CONTRACT)
        self.assertIsNone(self.waiting("t_plain"))
        self.closeout("t_ready", status="ready")
        self.assertIsNone(self.waiting("t_ready"))
        self.assertIsNone(self.waiting("t_missing"))

    def test_a_card_the_owner_parked_is_not_waiting(self):
        self.event(self.db, "t_co", "blocked", {"reason": OWNER_STOP % "t_co"})
        self.assertIsNone(self.waiting("t_co"))

    def test_resume_lists_it_as_waiting_and_all_leaves_it(self):
        entries = {e["id"]: e for e in crew_card.resume_entries()}
        self.assertEqual("waiting", entries["t_co"]["kind"])
        self.assertIn("t_kid1", entries["t_co"]["why"])
        text = crew_card.resume_text("all")
        self.assertEqual("blocked", self.status(self.db, "t_co"))
        self.assertIn("waiting on its children", text)
        self.assertEqual([], [c for c in self.calls if "unblock" in c and "t_co" in c])


if __name__ == "__main__":
    unittest.main()
