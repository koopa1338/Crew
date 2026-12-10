#!/usr/bin/env python3
"""/crew-adopt --all-plain with a per-card fields file: --emit-fields writes it, --fields-file reads it as data."""
import json
import os
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import crew_card  # noqa: E402
from test_crew_adopt import PLAIN, AdoptCase, load_plugin  # noqa: E402

EMPTY = {"artifact": "", "for": "", "done_when": "", "proof_cmd": ""}


class BulkFieldsCase(AdoptCase):
    def setUp(self):
        super().setUp()
        self.plain(self.alpha_db, "t_a", "ready", workspace_path="/w/a")
        self.plain(self.alpha_db, "t_b", "todo", workspace_path="/w/b")
        self.plain(self.alpha_db, "t_c", "todo", workspace_path="/w/c")
        self.path = os.path.join(self.home, "fields.jsonl")

    def emit(self):
        rc, text, _ = crew_card.adopt_run(board="alpha", all_plain=True, emit_fields=self.path)
        self.assertEqual(0, rc, text)
        with open(self.path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def write(self, rows):
        with open(self.path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def run_file(self, **kw):
        return crew_card.adopt_run(board="alpha", all_plain=True, fields_file=self.path, apply=True, yes=True, **kw)


class EmitTests(BulkFieldsCase):
    def test_one_object_per_eligible_card_with_the_derivable_fields_filled(self):
        before = self.rows(self.alpha_db)
        rows = self.emit()
        self.assertEqual({"t_a", "t_b", "t_c"}, {r["id"] for r in rows})
        a = [r for r in rows if r["id"] == "t_a"][0]
        self.assertEqual({"id", "title", "status", "assignee", "role", "lands", "artifact", "for", "done_when",
                          "proof_cmd"}, set(a))
        self.assertEqual(("Fix login t_a", "ready", "coder", "worker", "/w/a"),
                         (a["title"], a["status"], a["assignee"], a["role"], a["lands"]))
        self.assertEqual(EMPTY, {k: a[k] for k in EMPTY})
        self.assertEqual(before, self.rows(self.alpha_db))
        self.assertEqual([], self.calls)

    def test_emit_is_plan_only_and_needs_all_plain(self):
        for kw in ({"apply": True, "yes": True, "all_plain": True}, {"card": "t_a"}):
            with self.assertRaises(ValueError):
                crew_card.adopt_run(board="alpha", emit_fields=self.path, **kw)
        self.assertFalse(os.path.exists(self.path))

    def test_the_slash_command_takes_the_two_flags(self):
        out = load_plugin()._cmd_adopt("--board alpha --all-plain --emit-fields %s" % self.path)
        self.assertIn("wrote 3 card(s)", out)
        self.assertEqual(3, len(self.emit()))


class FieldsFileTests(BulkFieldsCase):
    def fill(self, rows, ids):
        for r in rows:
            if r["id"] in ids:
                r.update(artifact="art " + r["id"], **{"for": "team", "done_when": "done " + r["id"]})
        return rows

    def test_filled_cards_are_adopted_and_unfilled_ones_are_reported_and_left_alone(self):
        rows = self.fill(self.emit(), {"t_a", "t_b"})
        self.write(rows)
        rc, text, _ = self.run_file()
        self.assertEqual(0, rc, text)
        for cid in ("t_a", "t_b"):
            body = self.row(self.alpha_db, cid)[2]
            self.assertTrue(crew_card.is_crew_body(body))
            self.assertEqual("done " + cid, crew_card.parse_contract(body)["done_when"])
            self.assertEqual("crew-worker", self.row(self.alpha_db, cid)[1])
        self.assertEqual(("todo", "coder", PLAIN), self.row(self.alpha_db, "t_c"))
        self.assertFalse(crew_card.is_crew_body(self.row(self.alpha_db, "t_c")[2]))
        self.assertIn("needs you: t_c", text)
        self.assertIn("Artifact", text.split("needs you: t_c", 1)[1])

    def test_a_half_filled_line_is_not_adopted(self):
        rows = self.fill(self.emit(), {"t_a", "t_b", "t_c"})
        [r for r in rows if r["id"] == "t_b"][0]["done_when"] = "  "
        self.write(rows)
        _, text, _ = self.run_file()
        self.assertIn("needs you: t_b", text)
        self.assertFalse(crew_card.is_crew_body(self.row(self.alpha_db, "t_b")[2]))
        self.assertTrue(crew_card.is_crew_body(self.row(self.alpha_db, "t_c")[2]))

    def test_role_lands_and_proof_cmd_come_from_the_file_and_nothing_is_executed(self):
        marker = os.path.join(self.home, "ran")
        rows = self.fill(self.emit(), {"t_a"})
        a = [r for r in rows if r["id"] == "t_a"][0]
        a.update(role="content", lands="/elsewhere", proof_cmd="touch %s" % marker)
        self.write(rows)
        rc, text, _ = self.run_file()
        self.assertEqual(0, rc, text)
        parsed = crew_card.parse_contract(self.row(self.alpha_db, "t_a")[2])
        self.assertEqual(("content", "/elsewhere", "touch %s" % marker),
                         (parsed["role"], parsed["lands"], parsed["proof_cmd"]))
        self.assertFalse(os.path.exists(marker))

    def test_a_card_without_a_proof_cmd_gets_none(self):
        self.write(self.fill(self.emit(), {"t_a"}))
        self.run_file()
        self.assertEqual("", crew_card.parse_contract(self.row(self.alpha_db, "t_a")[2])["proof_cmd"])

    def test_an_unknown_id_in_the_file_is_reported_and_the_rest_still_goes(self):
        rows = self.fill(self.emit(), {"t_a"})
        rows.append(dict(EMPTY, id="t_ghost", artifact="x", **{"for": "y"}, done_when="z"))
        self.write(rows)
        rc, text, _ = self.run_file()
        self.assertEqual(4, rc)
        self.assertIn("unknown id", text)
        self.assertIn("t_ghost", text)
        self.assertTrue(crew_card.is_crew_body(self.row(self.alpha_db, "t_a")[2]))

    def test_a_malformed_file_is_refused_before_anything_changes(self):
        before = self.rows(self.alpha_db)
        for content in ("not json\n", "[1]\n", '{"id": "t_a", "artifact": 5}\n', '{"title": "x"}\n'):
            Path(self.path).write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError):
                self.run_file()
        self.assertEqual(before, self.rows(self.alpha_db))

    def test_plan_only_with_a_fields_file_changes_nothing(self):
        self.write(self.fill(self.emit(), {"t_a", "t_b"}))
        before = self.rows(self.alpha_db)
        rc, text, plans = crew_card.adopt_run(board="alpha", all_plain=True, fields_file=self.path)
        self.assertEqual(0, rc, text)
        self.assertIn("plan only", text)
        self.assertEqual({"t_a": True, "t_b": True, "t_c": False}, {p["card"]: p["ready"] for p in plans})
        self.assertEqual(before, self.rows(self.alpha_db))
        self.assertEqual([], self.calls)


class SharedFieldTests(BulkFieldsCase):
    def test_one_shared_done_when_or_artifact_on_several_cards_is_refused(self):
        before = self.rows(self.alpha_db)
        for flag in ({"done_when": "all green"}, {"artifact": "a report"}):
            with self.assertRaises(ValueError) as ctx:
                crew_card.adopt_run(board="alpha", all_plain=True, apply=True, yes=True,
                                    overrides=dict({"audience": "t"}, **flag))
            self.assertIn("--fields-file", str(ctx.exception))
        self.assertEqual(before, self.rows(self.alpha_db))
        self.assertEqual([], self.calls)

    def test_a_shared_field_with_a_fields_file_is_refused_too(self):
        self.write(self.emit())
        with self.assertRaises(ValueError):
            self.run_file(overrides={"done_when": "all green"})

    def test_one_card_may_still_take_flags(self):
        conn = __import__("sqlite3").connect(self.alpha_db)
        conn.execute("update tasks set status = 'done' where id in ('t_b', 't_c')")
        conn.commit()
        conn.close()
        rc, text, _ = crew_card.adopt_run(board="alpha", all_plain=True, apply=True, yes=True,
                                          overrides={"artifact": "a", "audience": "t", "done_when": "d"})
        self.assertEqual(0, rc, text)
        self.assertTrue(crew_card.is_crew_body(self.row(self.alpha_db, "t_a")[2]))


if __name__ == "__main__":
    unittest.main()
