#!/usr/bin/env python3
"""The skills a card force-loads follow its lane: crew-verifier while the card is with its verifier, the writer's
crew-role-<role> again afterwards. A real kernel board (tests/kernel_board.py), so tasks.skills is the kernel's column."""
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

import crew_card  # noqa: E402
import kernel_board as K  # noqa: E402

BODY = "Role: worker\nVerify: %s\nGOAL: g\nDone when: d\n\nproof command: true\n"


class LaneSkillsCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.home = tempfile.mkdtemp(prefix="crew-lane-skills-")
        os.environ["HERMES_HOME"] = self.home
        for k in ("HERMES_KANBAN_DB", "KANBAN_DB", "CREW_BOARD", "HERMES_KANBAN_BOARD", "CREW_PROFILE_PREFIX"):
            os.environ.pop(k, None)
        self.kb, self.conn, self.path = K.open_board(self.home)
        self.addCleanup(self.cleanup)
        for p in (mock.patch.object(crew_card, "review_skills", return_value=["crew-verifier"]),
                  mock.patch.object(crew_card, "card_skills", lambda assignee, role: ["crew-role-%s" % role])):
            p.start()
            self.addCleanup(p.stop)

    def cleanup(self):
        self.conn.close()
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.home, ignore_errors=True)

    def card(self, verify="independent", skills=("crew-role-worker",)):
        cid = self.kb.create_task(self.conn, title="t", body=BODY % verify, assignee="crew-worker",
                                  skills=list(skills))
        return cid

    def skills(self, cid):
        return json.loads(self.conn.execute("select skills from tasks where id = ?", (cid,)).fetchone()[0] or "[]")

    def lanes(self, cid):
        return [json.loads(r[0]).get("lane") for r in self.conn.execute(
            "select payload from task_events where task_id = ? and kind = 'crew_skills' order by id", (cid,))]


class SkillsForReviewTests(LaneSkillsCase):
    def test_independent_card_gets_the_verifier_skill_and_an_event(self):
        cid = self.card()
        self.assertEqual(["crew-verifier"], crew_card.skills_for_review(cid))
        self.assertEqual(["crew-verifier"], self.skills(cid))
        self.assertEqual(["review"], self.lanes(cid))
        ev = json.loads(self.conn.execute("select payload from task_events where kind = 'crew_skills'").fetchone()[0])
        self.assertEqual(["crew-role-worker"], ev["was"])

    def test_second_call_is_a_no_op(self):
        cid = self.card()
        crew_card.skills_for_review(cid)
        self.assertIsNone(crew_card.skills_for_review(cid))
        self.assertEqual(["review"], self.lanes(cid))

    def test_proof_card_is_left_alone(self):
        cid = self.card(verify="proof")
        self.assertIsNone(crew_card.skills_for_review(cid))
        self.assertEqual(["crew-role-worker"], self.skills(cid))
        self.assertEqual([], self.lanes(cid))

    def test_writer_skill_comes_back_once(self):
        cid = self.card()
        crew_card.skills_for_review(cid)
        self.assertEqual(["crew-role-worker"], crew_card.skills_for_writer(cid))
        self.assertEqual(["crew-role-worker"], self.skills(cid))
        self.assertEqual(["review", "writer"], self.lanes(cid))
        self.assertIsNone(crew_card.skills_for_writer(cid))

    def test_never_swapped_card_is_not_touched_by_skills_for_writer(self):
        cid = self.card()
        self.assertIsNone(crew_card.skills_for_writer(cid))
        self.assertEqual([], self.lanes(cid))

    def test_a_second_review_after_the_writer_swaps_again(self):
        cid = self.card()
        crew_card.skills_for_review(cid)
        crew_card.skills_for_writer(cid)
        self.assertEqual(["crew-verifier"], crew_card.skills_for_review(cid))
        self.assertEqual(["review", "writer", "review"], self.lanes(cid))


class RepinForReviewTests(LaneSkillsCase):
    def test_result_carries_skills_when_swapped(self):
        cid = self.card()
        with mock.patch.object(crew_card, "repin_model_for_review", return_value={"action": "unchanged"}):
            res = crew_card.repin_for_review(cid)
        self.assertEqual(["crew-verifier"], res["skills"])
        self.assertEqual("unchanged", res["action"])
        self.assertNotIn("skills_error", res)

    def test_a_failing_swap_is_reported_not_raised(self):
        cid = self.card()
        with mock.patch.object(crew_card, "repin_model_for_review", return_value={"action": "pinned"}), \
                mock.patch.object(crew_card, "set_card_skills", side_effect=RuntimeError("db locked")):
            res = crew_card.repin_for_review(cid)
        self.assertEqual("pinned", res["action"])
        self.assertIn("db locked", res["skills_error"])
        self.assertNotIn("skills", res)


if __name__ == "__main__":
    unittest.main()
