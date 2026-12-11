#!/usr/bin/env python3
"""Proof that the failure policy heals a dead key and a repeated failure mechanically.

Seeded on a scratch board of this proof's own through the real heal entry point
(crew_heal.heal_card), with the kernel's own schema:

  1. a ready card with a 401 is blocked needs_input once, with one sanitized comment and no
     secret in the reason, and a second pass changes nothing
  2. the same card on a quota 429 text still takes the dead_model path
  3. a ready card with two timed-out runs blocks transiently, naming max-runtime/split
  4. an owner-parked card with two timed-out runs is untouched

Run:  python3 crew_failure_policy_proof.py
Exit: 0 when every check passes, 1 otherwise.
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import crew_card  # noqa: E402
import crew_heal  # noqa: E402
import crew_proof_board  # noqa: E402

FAILS = []
BODY = "Role: worker\nCoordinator: proof/x\nBudget: 200000 tokens\n\nGOAL: proof\nDone when: done\n\nproof command: true\n"
AUTH = "fp_auth"
QUOTA = "fp_quota"
TIMEOUT = "fp_timeout"
PARKED = "fp_parked"
SECRET = "sk" + "-" + "proof-secret-value-1234567890"


def check(name, ok, detail=""):
    print("%-62s %s  %s" % (name, "PASS" if ok else "FAIL", str(detail)[:90]))
    if not ok:
        FAILS.append(name)


def rows(db, sql, args=()):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()


def main():
    tmp = tempfile.mkdtemp(prefix="crew-failure-policy-proof-")
    db = os.path.join(tmp, "kanban.db")
    try:
        if not crew_proof_board.init_board(db):
            print("PROOF FAIL: the scratch board could not be created")
            return 1
        now = int(time.time())
        conn = sqlite3.connect(db)
        for cid, err, status in (
                (AUTH, "HTTP 401 Invalid credential api_key=%s" % SECRET, "ready"),
                (QUOTA, "HTTP 429 quota exceeded", "ready"),
                (TIMEOUT, "run timed out after 600s", "ready"),
                (PARKED, "run timed out after 600s", "blocked")):
            conn.execute(
                "insert into tasks (id, title, body, assignee, status, priority, created_by, created_at, "
                "workspace_kind, workspace_path, last_failure_error) values "
                "(?,?,?,'crew-probe',?,0,'owner',?,'scratch',?,?)",
                (cid, "failure policy %s" % cid, BODY, status, now, os.path.join(tmp, "ok"), err))
            if cid in (TIMEOUT, PARKED):
                for _ in range(2):
                    conn.execute(
                        "insert into task_runs (task_id, profile, status, started_at, ended_at, "
                        "outcome, error, summary, last_heartbeat_at) values "
                        "(?,?,?,?,?,?,?,?,?)",
                        (cid, "crew-worker", "timed_out", now - 900, now - 600,
                         "run timed out after 600s", "run timed out after 600s",
                         "run timed out after 600s", now - 600))
            if cid == PARKED:
                conn.execute(
                    "insert into task_events (task_id, run_id, kind, payload, created_at) "
                    "values (?,?,?,?,?)",
                    (cid, None, "blocked",
                     json.dumps({"reason": crew_card.owner_stop_reason(cid), "kind": "needs_input"}), now))
        conn.commit()
        conn.close()

        def card(cid):
            row = rows(db, "select id, status, last_failure_error, assignee from tasks "
                           "where id = ?", (cid,))[0]
            return row

        def heal_events(cid, cls):
            out = []
            for r in rows(db, "select payload from task_events where task_id = ? and kind = 'self_heal'", (cid,)):
                d = json.loads(r["payload"] or "{}")
                if d.get("class") == cls:
                    out.append(d)
            return out

        def task(cid):
            return rows(db, "select status, block_kind, last_failure_error from tasks where id = ?",
                        (cid,))[0]

        def blocked_reason(cid):
            r = rows(db, "select payload from task_events where task_id = ? and kind = 'blocked' "
                         "order by id desc limit 1", (cid,))
            return json.loads(r[0]["payload"] or "{}").get("reason", "") if r else ""

        def comments(cid):
            return rows(db, "select body from task_comments where task_id = ? order by id", (cid,))

        crew_heal.KANBAN_DB = db

        got = crew_heal.heal_card(card(AUTH), False)
        t = task(AUTH)
        check("a 401 card is blocked for the owner once (auth lane)",
              got and got.get("class") == "auth" and got.get("fixed") is True
              and t["status"] == "blocked" and t["block_kind"] == "needs_input",
              "%s %s/%s" % (got, t["status"], t["block_kind"]))
        reason = blocked_reason(AUTH)
        comm = comments(AUTH)
        check("the block reason and the one comment carry no secret",
              "provider credential rejected" in reason and SECRET not in reason
              and SECRET not in "".join(c["body"] for c in comm) and len(heal_events(AUTH, "auth")) == 1
              and len(comm) == 1,
              reason[:90])
        again = crew_heal.heal_card(card(AUTH), False)
        check("a second auth pass changes nothing",
              again is None and len(heal_events(AUTH, "auth")) == 1 and len(comments(AUTH)) == 1,
              str(again))

        got = crew_heal.heal_card(card(QUOTA), False)
        check("a quota 429 still takes the dead_model path",
              got and got.get("class") == "dead_model" and len(heal_events(QUOTA, "dead_model")) == 1
              and task(QUOTA)["status"] == "ready",
              "%s %s" % (got, task(QUOTA)["status"]))

        got = crew_heal.heal_card(card(TIMEOUT), False)
        t = task(TIMEOUT)
        check("repeated timeouts block transiently naming max-runtime/split",
              got and got.get("class") == "timeout" and got.get("fixed") is True
              and t["status"] == "blocked" and t["block_kind"] == "transient"
              and "max runtime" in blocked_reason(TIMEOUT),
              "%s %s/%s" % (got, t["status"], t["block_kind"]))
        again = crew_heal.heal_card(card(TIMEOUT), False)
        check("a second repeat-heal pass changes nothing",
              again is None and len(heal_events(TIMEOUT, "timeout")) == 1,
              str(again))

        before = task(PARKED)
        got = crew_heal.heal_card(card(PARKED), False)
        check("an owner-parked card is untouched by repeat healing",
              got is None and task(PARKED)["status"] == before["status"]
              and not heal_events(PARKED, "timeout"),
              "%s %s" % (got, task(PARKED)["status"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print("PROOF FAIL: %d check(s) failed: %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("PROOF OK: a dead key blocks for the owner once, quota still reroutes, repeated timeouts "
          "block transiently, and an owner park is left alone")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
