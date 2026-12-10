#!/usr/bin/env python3
"""Proof that the owner can take and finish a card himself, proof-checked.

Seeded on a scratch board of this proof's own through the real entry points
(crew_card.take_text / done_text), with the kernel's own schema:

  1. take a seeded ready card with a seeded worktree -> parked with the take mark,
     brief printed (contract, git status, amendments; worker notes omitted),
     resume all leaves it
  2. done with a passing proof -> completed, PASS verdict recorded
  3. done with a failing proof -> not closed, override form printed
  4. done with --override -> closed with the audit comment
  5. an agent/tool-call context (HERMES_KANBAN_TASK set) is refused

Run:  python3 crew_take_proof.py
Exit: 0 when every check passes, 1 otherwise.
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest.mock as mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
TESTS = os.path.join(HERE, "..", "tests")
if TESTS not in sys.path:
    sys.path.insert(0, TESTS)
import crew_card  # noqa: E402
import crew_stop  # noqa: E402
import crew_proof_board  # noqa: E402
import kernel_board as K  # noqa: E402

FAILS = []
PASS_BODY = ("Role: worker\nCoordinator: proof/x\nBudget: 200000 tokens\nVerify: proof\n\n"
             "GOAL: ship it\nArtifact: a page\nLands at: /tmp/x\nFor: the owner\nConstraints: keep it small\n"
             "Done when: it answers\n\nproof command: true\n\n"
             "Worker notes:\ninternal hint only\n")
FAIL_BODY = PASS_BODY.replace("proof command: true", "proof command: false").replace("internal hint only\n", "")


def check(name, ok, detail=""):
    print("%-62s %s  %s" % (name, "PASS" if ok else "FAIL", str(detail)[:90]))
    if not ok:
        FAILS.append(name)


def git(path, *args):
    subprocess.run(["git", "-C", path] + list(args), capture_output=True, text=True, timeout=30, check=True)


def main():
    tmp = tempfile.mkdtemp(prefix="crew-take-proof-")
    db = os.path.join(tmp, "kanban.db")
    try:
        if not crew_proof_board.init_board(db):
            print("PROOF FAIL: the scratch board could not be created")
            return 1
        kb, conn, _path = K.open_board(tmp)
        keep_env = dict(os.environ)
        os.environ["KANBAN_DB"] = db
        os.environ["HERMES_KANBAN_DB"] = db
        os.environ.pop("HERMES_KANBAN_TASK", None)
        os.environ.pop("CREW_COORDINATOR_TURN", None)
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws)
        git(ws, "init", "-q")
        git(ws, "config", "user.email", "t@t.t")
        git(ws, "config", "user.name", "t")
        Path(ws, "tracked.txt").write_text("one\n")
        git(ws, "add", ".")
        git(ws, "commit", "-qm", "init")
        fake = K.kernel_cli(db)
        real_run = subprocess.run

        def routed(argv, **kw):
            return fake(argv, **kw) if "kanban" in list(argv) else real_run(argv, **kw)

        patches = [mock.patch.object(crew_card.subprocess, "run", routed),
                   mock.patch.object(crew_stop, "KANBAN_DB", db)]
        for p in patches:
            p.start()

        def card(body=PASS_BODY, title="take me", running=False):
            cid = kb.create_task(conn, title=title, body=body, assignee="crew-worker",
                                 workspace_kind="worktree", workspace_path=ws)
            if running:
                kb.claim_task(conn, cid, claimer="crew-worker")
            crew_card.record_origin(cid, env={"origin": "", "session": "s"},
                                    proof_cmd=crew_card.proof_cmd(body) or "")
            return cid

        def task(cid):
            return kb.get_task(conn, cid)

        def comments(cid):
            return [r[0] for r in conn.execute(
                "select body from task_comments where task_id = ? order by id", (cid,)).fetchall()]

        running = card(title="running card", running=True)
        out = crew_card.take_text(running)
        check("take refuses a running card without --force",
              "running" in out and "--force" in out and not crew_card.taken_by_owner(db, running), out[:90])

        Path(ws, "dirty.txt").write_text("dirty work\n")
        ready = card()
        kb.add_comment(conn, ready, "owner", "amended scope: only the header")
        brief = crew_card.take_text(ready)
        check("take parks with the owner mark and prints the brief",
              bool(crew_card.taken_by_owner(db, ready)) and crew_card.parked_by_owner(db, ready) > 0
              and "taken by the owner (crew-take)" in comments(ready)
              and "Amendments:" in brief and "amended scope" in brief and "dirty.txt" in brief
              and "internal hint only" not in brief and "Goal: ship it" in brief
              and "proof command: true" in brief, brief[:120].replace("\n", " "))
        crew_card.resume_text("all")
        check("resume all leaves a taken card alone",
              task(ready).status in ("blocked", "scheduled") and bool(crew_card.taken_by_owner(db, ready)),
              task(ready).status)

        rc, out = crew_card.done_text(ready)
        check("done PASS closes the card with a PASS verdict",
              rc == 0 and task(ready).status == "done"
              and any(v.get("verdict") == "PASS" for v in crew_card.all_verdicts(ready)), out[:90])

        failing = card(body=FAIL_BODY, title="failing card")
        crew_card.take_text(failing)
        rc, out = crew_card.done_text(failing)
        check("done FAIL leaves the card open and prints the override form",
              rc == 1 and task(failing).status != "done" and "--override" in out, out[:90])
        rc, out = crew_card.done_text(failing, override="short")
        check("override under 10 chars is refused",
              rc == 4 and task(failing).status != "done", out[:90])
        rc, out = crew_card.done_text(failing, override="proof is wrong on this box, owner checked manually")
        comm = comments(failing)
        check("done --override closes with the audit comment",
              rc == 0 and task(failing).status == "done"
              and any(c.startswith("owner override:") and "proof was FAIL" in c for c in comm), out[:90])

        plain = card(title="agent context card")
        saved = os.environ.get("HERMES_KANBAN_TASK")
        os.environ["HERMES_KANBAN_TASK"] = plain
        try:
            out_take = crew_card.take_text(plain)
            rc_done, out_done = crew_card.done_text(plain)
        finally:
            if saved is None:
                os.environ.pop("HERMES_KANBAN_TASK", None)
            else:
                os.environ["HERMES_KANBAN_TASK"] = saved
        check("an agent/tool-call context is refused",
              "refused" in out_take and rc_done == 4 and "refused" in out_done
              and not crew_card.taken_by_owner(db, plain), out_take[:90])
        for p in reversed(patches):
            p.stop()
        os.environ.clear()
        os.environ.update(keep_env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print("PROOF FAIL: %d check(s) failed: %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("PROOF OK: take parks and briefs, done closes on PASS, FAIL stays open, "
          "--override closes with the audit trail, agent contexts are refused")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
