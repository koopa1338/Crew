#!/usr/bin/env python3
"""/crew-stop, crew_diagnose and /crew-graph reach a card on a board that is not the current one.

Throwaway boards and HERMES_HOME only. `hermes kanban` is replaced by a recorder that applies the park to the board
named by the HERMES_KANBAN_DB it is handed, so a stop that parks on the wrong board shows.
"""
import contextlib
import io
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

import module_env  # noqa: E402
import tempfile  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="crew-boards-stop-")
module_env.pin(globals(), KANBAN_DB=os.path.join(_TMP, "not-the-live-board.db"))
module_env.pin(globals(), HERMES_HOME=os.path.join(_TMP, "home"))

import crew_card  # noqa: E402
import crew_diagnose  # noqa: E402
import crew_graph  # noqa: E402
import crew_stop  # noqa: E402
import crew_tools  # noqa: E402
from test_crew_board_resolve import BODY, BoardCase  # noqa: E402

PLAIN = "a plain note, no contract in it"
SCHEMA = (
    "create table if not exists tasks (id text primary key, title text, status text, assignee text, body text,"
    " model_override text, provider_override text, created_by text, created_at integer, block_kind text,"
    " result text, last_failure_error text, consecutive_failures integer default 0, session_id text,"
    " started_at integer, completed_at integer, skills text);"
    "create table if not exists task_events (id integer primary key autoincrement, task_id text, run_id text,"
    " kind text, payload text, created_at integer);"
    "create table if not exists task_runs (id integer primary key autoincrement, task_id text, status text,"
    " worker_pid integer, summary text, error text, started_at integer, ended_at integer, profile text);"
    "create table if not exists task_links (parent_id text, child_id text);")


class MultiBoardCase(BoardCase):
    def setUp(self):
        super().setUp()
        for db in (self.default_db, self.alpha_db, self.beta_db):
            conn = sqlite3.connect(db)
            conn.executescript("drop table if exists tasks; drop table if exists task_events;" + SCHEMA)
            conn.commit()
            conn.close()
        self.dbs = {"default": self.default_db, "alpha": self.alpha_db, "beta": self.beta_db}
        self.calls = []
        for p in (mock.patch.object(crew_stop.subprocess, "run", side_effect=self.fake_hermes),
                  mock.patch.object(crew_card.subprocess, "run", side_effect=self.fake_hermes),
                  mock.patch.object(crew_stop, "KANBAN_DB", self.default_db),
                  mock.patch.object(crew_stop, "close_sessions", return_value=([], [])),
                  mock.patch.object(crew_card, "hermes_bin", return_value="hermes")):
            p.start()
            self.addCleanup(p.stop)

    def fake_hermes(self, cmd, **kw):
        argv = [str(a) for a in cmd]
        db = (kw.get("env") or {}).get("HERMES_KANBAN_DB")
        self.calls.append((argv, db))
        verb = argv[2] if len(argv) > 2 else ""
        if verb in ("schedule", "block") and db:
            cid = argv[3]
            conn = sqlite3.connect(db)
            conn.execute("update tasks set status = ? where id = ?", ("scheduled" if verb == "schedule" else "blocked", cid))
            conn.execute("insert into task_events (task_id, kind, payload) values (?, ?, ?)",
                         (cid, "scheduled" if verb == "schedule" else "blocked", json.dumps({"reason": argv[-1]})))
            conn.commit()
            conn.close()
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    def status(self, db, cid):
        conn = sqlite3.connect(db)
        try:
            return conn.execute("select status from tasks where id = ?", (cid,)).fetchone()[0]
        finally:
            conn.close()

    def stop(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, text = crew_stop.run(list(argv))
        return code, text


class StopTests(MultiBoardCase):
    def test_a_named_card_on_another_board_is_parked_there(self):
        self.card(self.alpha_db, "t_aaaa", "todo")
        code, text = self.stop("t_aaaa")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.status(self.alpha_db, "t_aaaa"), "scheduled")
        self.assertEqual([db for argv, db in self.calls if argv[2] == "schedule"], [self.alpha_db])

    def test_an_unknown_card_is_still_unknown(self):
        self.card(self.alpha_db, "t_aaaa", "todo")
        self.assertEqual(self.stop("t_nope")[0], 3)

    def test_the_default_form_stays_on_the_current_board(self):
        self.card(self.default_db, "t_dddd", "todo")
        self.card(self.alpha_db, "t_aaaa", "todo")
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.status(self.default_db, "t_dddd"), "scheduled")
        self.assertEqual(self.status(self.alpha_db, "t_aaaa"), "todo")

    def test_all_spans_every_live_board_and_never_touches_plain_cards(self):
        self.card(self.default_db, "t_dddd", "todo")
        self.card(self.alpha_db, "t_aaaa", "todo")
        self.card(self.beta_db, "t_bbbb", "todo")
        self.card(self.beta_db, "t_plan", "todo", body=PLAIN)
        self.card(self.alpha_db, "t_done", "done")
        code, text = self.stop("--all")
        self.assertEqual(code, 0, text)
        for db, cid in ((self.default_db, "t_dddd"), (self.alpha_db, "t_aaaa"), (self.beta_db, "t_bbbb")):
            self.assertEqual(self.status(db, cid), "scheduled")
        self.assertEqual(self.status(self.beta_db, "t_plan"), "todo")
        self.assertEqual(self.status(self.alpha_db, "t_done"), "done")
        self.assertNotIn("t_plan", text)

    def test_the_archived_board_is_left_alone_by_all(self):
        self.card(self.gone_db, "t_gone", "todo")
        self.card(self.alpha_db, "t_aaaa", "todo")
        self.assertEqual(self.stop("--all")[0], 0)
        self.assertEqual(self.status(self.gone_db, "t_gone"), "todo")

    def test_board_parks_only_that_board(self):
        self.card(self.default_db, "t_dddd", "todo")
        self.card(self.alpha_db, "t_aaaa", "todo")
        self.assertEqual(self.stop("--board", "alpha")[0], 0)
        self.assertEqual(self.status(self.alpha_db, "t_aaaa"), "scheduled")
        self.assertEqual(self.status(self.default_db, "t_dddd"), "todo")

    def test_an_unknown_board_is_refused(self):
        self.assertEqual(self.stop("--board", "nope")[0], 2)

    def test_a_card_id_with_all_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            crew_stop.run(["t_aaaa", "--all"])

    def test_the_module_board_is_restored_after_a_run(self):
        self.card(self.alpha_db, "t_aaaa", "todo")
        self.stop("t_aaaa")
        self.assertEqual(crew_stop.KANBAN_DB, self.default_db)

    def event(self, db, cid, kind, payload):
        conn = sqlite3.connect(db)
        conn.execute("insert into task_events (task_id, kind, payload) values (?, ?, ?)", (cid, kind, json.dumps(payload)))
        conn.commit()
        conn.close()

    def test_all_parks_a_card_waiting_on_a_question_and_the_question_stays_the_owners(self):
        self.card(self.alpha_db, "t_qqqq", "blocked")
        self.event(self.alpha_db, "t_qqqq", "blocked", {"reason": "needs a decision"})
        self.event(self.alpha_db, "t_qqqq", "crew_decision", {"decision": "ask_owner", "question": "Which region?"})
        self.card(self.beta_db, "t_bbbb", "todo")
        code, text = self.stop("--all")
        self.assertEqual(code, 0, text)
        self.assertEqual("scheduled", self.status(self.alpha_db, "t_qqqq"))
        entries = {e["id"]: e for e in crew_card.resume_entries()}
        self.assertEqual("needs-you", entries["t_qqqq"]["kind"])
        self.assertEqual("Which region?", entries["t_qqqq"]["ask"])
        self.assertEqual("parked", entries["t_bbbb"]["kind"])
        self.assertIn("Which region?", crew_card.resume_text())
        out = crew_card.resume_text("all")
        self.assertIn("needs you: alpha  t_qqqq", out)
        self.assertEqual("scheduled", self.status(self.alpha_db, "t_qqqq"))
        self.assertFalse([a for a, _ in self.calls if "unblock" in a and "t_qqqq" in a])


class StopPinTests(MultiBoardCase):
    def pin(self, db, task=None):
        os.environ["HERMES_KANBAN_DB"] = db
        if task:
            os.environ["HERMES_KANBAN_TASK"] = task

    def test_a_pinned_run_never_finds_a_card_on_another_board(self):
        self.card(self.beta_db, "t_bbbb", "running")
        for task in (None, "t_worker"):
            self.pin(self.default_db, task)
            self.assertIsNone(crew_stop.db_of("t_bbbb"))
            self.assertEqual(3, self.stop("t_bbbb")[0])
        self.assertEqual("running", self.status(self.beta_db, "t_bbbb"))
        self.assertFalse([a for a, _ in self.calls if "t_bbbb" in a])

    def test_a_dispatched_run_without_a_pin_does_not_search_either(self):
        self.card(self.beta_db, "t_bbbb", "running")
        os.environ["HERMES_KANBAN_TASK"] = "t_worker"
        self.assertIsNone(crew_stop.db_of("t_bbbb"))

    def test_a_pinned_run_finds_its_own_card(self):
        self.card(self.default_db, "t_dddd", "todo")
        self.pin(self.default_db, "t_worker")
        self.assertEqual(self.default_db, crew_stop.db_of("t_dddd"))

    def test_all_and_another_board_are_refused_under_a_pin_and_nothing_is_parked(self):
        for db, cid in ((self.default_db, "t_dddd"), (self.alpha_db, "t_aaaa"), (self.beta_db, "t_bbbb")):
            self.card(db, cid, "todo")
        self.pin(self.default_db)
        for argv in (("--all",), ("--board", "beta")):
            code, text = self.stop(*argv)
            self.assertEqual(2, code)
            self.assertIn("refused", text)
            self.assertIn("pinned", text)
            with self.assertRaises(ValueError):
                crew_stop.scope_dbs(argv[-1] if argv[0] == "--board" else None, argv[0] == "--all")
        self.assertEqual([], self.calls)
        self.assertEqual(["todo"] * 3, [self.status(db, c) for db, c in ((self.default_db, "t_dddd"),
                                                                          (self.alpha_db, "t_aaaa"),
                                                                          (self.beta_db, "t_bbbb"))])
        self.assertEqual(0, self.stop("--board", "default")[0])
        self.assertEqual("scheduled", self.status(self.default_db, "t_dddd"))


class DiagnoseTests(MultiBoardCase):
    def test_a_card_on_another_board_is_found(self):
        self.card(self.alpha_db, "t_aaaa", "blocked")
        rows = crew_diagnose.board_rows(None, "t_aaaa")
        self.assertEqual([r[0] for r in rows], ["t_aaaa"])

    def test_an_explicit_board_reads_that_board(self):
        self.card(self.beta_db, "t_bbbb", "blocked")
        self.card(self.default_db, "t_dddd", "blocked")
        rows = crew_diagnose.board_rows("blocked", None, "beta")
        self.assertEqual([r[0] for r in rows], ["t_bbbb"])

    def test_the_tool_takes_a_board(self):
        self.card(self.beta_db, "t_bbbb", "blocked")
        out = json.loads(crew_tools.crew_diagnose({"state": "blocked", "board": "beta"}))
        self.assertEqual(out["count"], 1)

    def test_the_tool_finds_a_card_without_a_board(self):
        self.card(self.alpha_db, "t_aaaa", "blocked")
        out = json.loads(crew_tools.crew_diagnose({"card": "t_aaaa"}))
        self.assertEqual(out["count"], 1)


class GraphTests(MultiBoardCase):
    def test_a_card_on_another_board_is_graphed(self):
        self.card(self.alpha_db, "t_aaaa", "todo")
        seen = []

        def spy(card_ref, steps_n=0):
            seen.append(crew_graph.kanban_db_path())
            return None, "spied"
        out = io.StringIO()
        with mock.patch.object(crew_graph, "build_graph", spy), contextlib.redirect_stdout(out):
            crew_graph.main(["--card", "t_aaaa", "--no-color"])
        self.assertEqual(seen, [self.alpha_db])

    def test_a_card_on_another_board_is_not_reported_missing(self):
        self.card(self.alpha_db, "t_aaaa", "todo")
        conn = sqlite3.connect(self.alpha_db)
        conn.execute("insert into task_runs (task_id, status, started_at, ended_at, profile) values (?,?,?,?,?)",
                     ("t_aaaa", "done", 1000, 1100, "crew-worker"))
        conn.commit()
        conn.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = crew_graph.main(["--card", "t_aaaa", "--no-color"])
        self.assertEqual(0, code, out.getvalue())
        self.assertIn("t_aaaa", out.getvalue())
        self.assertNotIn("card not found", out.getvalue())

    def test_an_unknown_card_is_not_found(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = crew_graph.main(["--card", "t_nope", "--no-color"])
        self.assertEqual(code, 1)
        self.assertIn("card not found", out.getvalue())


if __name__ == "__main__":
    unittest.main()
