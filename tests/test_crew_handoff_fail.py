#!/usr/bin/env python3
"""The retry hand-off carries the end of the last failing proof run, and verdict lines keep the output's end."""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("HERMES_BIN", "/bin/false")

import module_env  # noqa: E402

_HOME = tempfile.mkdtemp(prefix="crew-handoff-fail-")
module_env.pin(globals(), HERMES_HOME=_HOME, KANBAN_DB=os.path.join(_HOME, "kanban.db"))

import crew_card  # noqa: E402
import crew_handoff  # noqa: E402


def board(path, card="t_h1"):
    conn = sqlite3.connect(path)
    conn.executescript(
        "create table tasks (id text, title text, status text, workspace_kind text, workspace_path text, body text);"
        "create table task_runs (id integer, task_id text, profile text, status text, outcome text, summary text,"
        " error text, started_at real, ended_at real);"
        "create table task_comments (task_id text, author text, body text, created_at real);")
    conn.execute("insert into tasks values (?, 't', 'ready', null, null, 'Role: coder')", (card,))
    conn.execute("insert into task_runs values (1, ?, 'crew-coder', 'blocked', 'blocked', 'gate red', null, 1, 2)",
                 (card,))
    conn.commit()
    conn.close()


class VerdictTail(unittest.TestCase):
    def test_long_output_keeps_head_and_tail_short_output_only_head(self):
        out = "collected 900 items\n" + "." * 6000 + "\nFAILED tests/test_x.py::test_y - AssertionError\n1 failed"
        line = crew_card.record_verdict("t_tail", "pytest", 1, out, 0.1, by="crew-coder")
        self.assertTrue(line["output_head"].startswith("collected 900 items"))
        self.assertTrue(line["output_tail"].endswith("1 failed"))
        self.assertIn("FAILED tests/test_x.py::test_y", crew_card.verdict_excerpt(line))
        short = crew_card.record_verdict("t_tail", "pytest", 0, "ok", 0.1, by="crew-coder")
        self.assertNotIn("output_tail", short)
        self.assertEqual(crew_card.verdict_excerpt(short), "ok")


class HandoffFail(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="crew-handoff-board-")
        self.db = os.path.join(self.dir, "kanban.db")
        board(self.db)
        crew_handoff.KANBAN_DB = self.db
        os.environ.pop("HERMES_KANBAN_RUN_ID", None)

    def test_last_fail_is_handed_over_with_its_end(self):
        crew_card.record_verdict("t_h1", "cargo test", 101, "x" * 5000 + "\ntest foo::bar ... FAILED\n", 1.0,
                                 by="crew-coder")
        text = crew_handoff.handoff_text("t_h1")
        self.assertIn("last proof run FAILED (rc=101, by crew-coder): cargo test", text)
        self.assertIn("test foo::bar ... FAILED", text)
        self.assertNotIn("transcript is reachable", text)

    def test_a_later_pass_hides_the_old_fail(self):
        crew_card.record_verdict("t_h1", "make test", 2, "boom", 1.0, by="crew-coder")
        crew_card.record_verdict("t_h1", "make test", 0, "ok", 1.0, by="crew-coder")
        self.assertNotIn("FAILED", crew_handoff.handoff_text("t_h1"))


if __name__ == "__main__":
    unittest.main()
