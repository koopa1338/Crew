#!/usr/bin/env python3
"""Proof that the usage governor slows a real scratch board from a local fake meter.

The meter is a loopback HTTP server with a throwaway credential. It records only whether a usable
Authorization header arrived; neither value is printed. The board is made by Hermes' own kernel, and
all card movement goes through Crew's park and the kernel unblock wrapper.
"""
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
os.environ.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)
import crew_card  # noqa: E402
import crew_proof_board  # noqa: E402
import crew_usage  # noqa: E402


def _load_plugin():
    import importlib.util
    path = os.path.join(os.path.dirname(HERE), "__init__.py")
    spec = importlib.util.spec_from_file_location("crew_usage_proof_plugin", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

FAKE_KEY = "proof-only-not-a-real-credential"
FAILS = []
BODY = "Role: worker\nCoordinator: owner/s\nBudget: 200000 tokens\n\nGOAL: proof\nDone when: done\n\nproof command: true\n"


def check(name, ok, detail=""):
    print("%-62s %s  %s" % (name, "PASS" if ok else "FAIL", str(detail)[:90]))
    if not ok:
        FAILS.append(name)


class AcmeUsageAdapter:
    """A neutral fake meter reader: {"usage": {"rolling"|"weekly"|"monthly": {status, percent, resetsAt}}}. Crew ships
    no adapter, so the proof registers this one as `acme`."""

    def fetch(self, endpoint, key, timeout, opener, user_agent=None):
        import urllib.request
        request = urllib.request.Request(endpoint, headers={"Authorization": "Bearer " + key,
                                                            "Accept": "application/json",
                                                            "User-Agent": user_agent or crew_usage.USER_AGENT})
        with opener(request, timeout=timeout) as response:
            usage = json.load(response)["usage"]
        out = {}
        for name in crew_usage.WINDOWS + ("monthly",):
            raw = usage.get(name)
            if raw is None:
                continue
            out[name] = {"status": raw["status"], "percent": float(raw["percent"]), "resets_at": raw["resetsAt"],
                         "reset_epoch": crew_usage._reset_epoch(raw["resetsAt"])}
        return out


class MeterHandler(BaseHTTPRequestHandler):
    state = {"rolling": 30, "weekly": 20, "monthly": 5, "auth": False, "user_agent": "", "calls": 0, "rejected": 0}

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler's signature
        pass

    def do_GET(self):
        type(self).state["calls"] += 1
        header = self.headers.get("Authorization") or ""
        agent = self.headers.get("User-Agent") or ""
        type(self).state["auth"] = header == "Bearer " + FAKE_KEY
        type(self).state["user_agent"] = agent
        if agent.startswith("Python-urllib"):
            type(self).state["rejected"] += 1
            body = b"blocked user agent"
            self.send_response(403)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        reset = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0) + datetime.timedelta(hours=1)
        reset = reset.isoformat().replace("+00:00", "Z")
        body = {"usage": {name: {"status": "ok", "percent": type(self).state[name], "resetsAt": reset}
                          for name in ("rolling", "weekly", "monthly")}}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def connect_board(path):
    crew_proof_board.init_board(path)
    return crew_proof_board.connect(path)


def seed(conn, card_id, status, priority):
    conn.execute("delete from task_runs where task_id = ?", (card_id,))
    conn.execute("delete from task_events where task_id = ?", (card_id,))
    conn.execute("delete from task_comments where task_id = ?", (card_id,))
    conn.execute("delete from tasks where id = ?", (card_id,))
    conn.execute("insert into tasks (id, title, body, status, assignee, priority, created_at, created_by, "
                 "model_override, provider_override) values (?,?,?,?,?,?,?,?,?,?)",
                 (card_id, "PROBE usage governor", BODY, status, crew_card.FIXTURE_ASSIGNEE, priority,
                  int(time.time()), "crew-usage-proof", "acme-paid-1", "acme"))
    conn.commit()


def status(conn, card_id):
    row = conn.execute("select status from tasks where id = ?", (card_id,)).fetchone()
    return row[0] if row else "missing"


def newest_reason(conn, card_id):
    row = conn.execute("select payload from task_events where task_id = ? and kind in ('blocked','scheduled') "
                       "order by id desc limit 1", (card_id,)).fetchone()
    return (json.loads(row[0] or "{}") or {}).get("reason") or "" if row else ""


def comments(conn, card_id):
    return [row[0] for row in conn.execute("select body from task_comments where task_id = ? order by id", (card_id,))]


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), MeterHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    crew_usage.ADAPTERS["acme"] = AcmeUsageAdapter()
    # crew ships no allowance pools; the proof's cards are pinned to a paid acme model, which WARN parks only when
    # a pool maps it as paid
    _defaults = crew_card.roles_defaults
    crew_card.roles_defaults = lambda: dict(_defaults(), allowance_pool={"acme": {"_default": "paid", "free": ["acme-free-1"]}})
    scratch = tempfile.mkdtemp(prefix="crew-usage-proof-")
    db = os.path.join(scratch, "kanban.db")
    old_env = {key: os.environ.get(key) for key in ("HERMES_KANBAN_DB", "KANBAN_DB", "HERMES_HOME")}
    os.environ["HERMES_KANBAN_DB"] = db
    os.environ["KANBAN_DB"] = db
    os.environ["HERMES_HOME"] = crew_card.hermes_home()
    crew_card.hermes_bin = lambda: shutil.which("hermes") or "hermes"  # noqa: SLF001 - the CLI is the surface under proof
    try:
        conn = connect_board(db)
        cards = {"ready": "t_usage_ready", "low": "t_usage_warn", "running": "t_usage_running",
                 "question": "t_usage_question"}
        try:
            seed(conn, cards["ready"], "ready", 10)
            seed(conn, cards["low"], "ready", 0)
            seed(conn, cards["running"], "running", 0)
            seed(conn, cards["question"], "blocked", 0)
            settings = {"adapter": "acme", "endpoint": "http://127.0.0.1:%d/usage" % server.server_address[1],
                        "provider": "acme", "credential": "proof-row", "cache_seconds": 0,
                        "timeout_seconds": 5}
            monitor = crew_usage.UsageMonitor(settings, lambda _p, _c: FAKE_KEY)
            conn.close()

            snapshot = monitor.snapshot()
            check("the fake meter is read over loopback HTTP",
                  snapshot["active"] and snapshot["level"] == "OK" and MeterHandler.state["auth"]
                  and MeterHandler.state["user_agent"] == crew_usage.USER_AGENT
                  and MeterHandler.state["rejected"] == 0,
                  "calls=%d level=%s ua=%s rejected=%d" % (MeterHandler.state["calls"], snapshot["level"],
                                                           MeterHandler.state["user_agent"],
                                                           MeterHandler.state["rejected"]))

            MeterHandler.state["rolling"] = 70
            crew_usage.govern(board=None, monitor=monitor)
            conn = connect_board(db)
            check("WARN parks only the low-priority ready card",
                  status(conn, cards["low"]) == "blocked" and status(conn, cards["ready"]) == "ready"
                  and status(conn, cards["running"]) == "running" and status(conn, cards["question"]) == "blocked",
                  "low=%s high=%s" % (status(conn, cards["low"]), status(conn, cards["ready"])))
            check("the WARN park carries the governor reason and a visible comment",
                  newest_reason(conn, cards["low"]).startswith("usage-warn until ")
                  and any("crew usage governor" in text for text in comments(conn, cards["low"])),
                  newest_reason(conn, cards["low"])[:80])
            conn.close()

            MeterHandler.state["rolling"] = 95
            crew_usage.govern(board=None, monitor=monitor)
            conn = connect_board(db)
            check("HOLD parks the remaining ready card and leaves running/question cards alone",
                  status(conn, cards["ready"]) == "blocked" and status(conn, cards["running"]) == "running"
                  and status(conn, cards["question"]) == "blocked",
                  "ready=%s running=%s" % (status(conn, cards["ready"]), status(conn, cards["running"])))
            check("the HOLD park is visibly owned by the governor with its meter reason",
                  newest_reason(conn, cards["ready"]).startswith("usage-hold until ")
                  and any("crew usage governor" in text and "rolling 95" in text for text in comments(conn, cards["ready"])),
                  newest_reason(conn, cards["ready"])[:80])
            question_events = conn.execute("select count(*) from task_events where task_id = ? and kind = 'blocked'",
                                           (cards["question"],)).fetchone()[0]
            check("the owner question was not given a governor block", question_events == 0,
                  "question blocks=%s" % question_events)
            conn.close()

            MeterHandler.state["rolling"] = 20
            crew_usage.govern(board=None, monitor=monitor)
            conn = connect_board(db)
            check("OK releases exactly the governor-held cards",
                  status(conn, cards["ready"]) == "ready" and status(conn, cards["low"]) == "ready"
                  and status(conn, cards["question"]) == "blocked",
                  "ready=%s low=%s question=%s" % (status(conn, cards["ready"]), status(conn, cards["low"]),
                                                   status(conn, cards["question"])))
            conn.close()

            conn = connect_board(db)
            seed(conn, cards["ready"], "ready", 10)
            seed(conn, cards["low"], "ready", 0)
            seed(conn, cards["running"], "running", 0)
            seed(conn, cards["question"], "blocked", 0)
            plugin = _load_plugin()
            plugin._USAGE_TOOL = crew_usage
            crew_usage._MONITOR = monitor
            MeterHandler.state["rolling"] = 95
            before = {cid: conn.execute("select count(*) from task_events where task_id = ?", (cid,)).fetchone()[0]
                      for cid in cards.values()}
            plugin.crew_usage_tick()
            conn = connect_board(db)
            check("the registered dispatch-tick hook parks ready work and nothing else moved",
                  status(conn, cards["ready"]) == "blocked" and status(conn, cards["low"]) == "blocked"
                  and status(conn, cards["running"]) == "running" and status(conn, cards["question"]) == "blocked"
                  and conn.execute("select count(*) from task_events where task_id = ? and kind = 'blocked'",
                                   (cards["question"],)).fetchone()[0] == before[cards["question"]]
                  and conn.execute("select count(*) from task_events where task_id = ? and kind = 'blocked'",
                                   (cards["running"],)).fetchone()[0] == 0,
                  "ready=%s low=%s running=%s question=%s" % tuple(status(conn, cards[k]) for k in
                      ("ready", "low", "running", "question")))
            conn.close()
        finally:
            try:
                conn.close()
            except Exception:
                pass
    finally:
        server.shutdown()
        server.server_close()
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(scratch, ignore_errors=True)

    scratch_home = tempfile.mkdtemp(prefix="crew-usage-proof-home-")
    try:
        roles_dir = os.path.join(scratch_home, "roles", "crew")
        os.makedirs(roles_dir)
        with open(os.path.join(roles_dir, "roles.json"), "w", encoding="utf-8") as fh:
            json.dump({"roles": [{"name": "coordinator", "kind": "coordinator"},
                                 {"name": "worker", "kind": "writer"},
                                 {"name": "verifier", "kind": "verifier"}]}, fh)
        previous_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = scratch_home
        try:
            settings = crew_usage.load_settings()
        finally:
            if previous_home is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = previous_home
        check("a profile roles.json without usage_governor reads the provider's own limits through Hermes",
              settings.get("adapter") == "hermes" and not str(settings.get("endpoint") or "").strip(),
              "adapter=%s endpoint=%s" % (settings.get("adapter"), settings.get("endpoint")))
    finally:
        shutil.rmtree(scratch_home, ignore_errors=True)

    joined = "\n".join(FAILS)
    check("no credential value or authorization header was printed", FAKE_KEY not in joined and "Bearer" not in joined)
    if FAILS:
        print("PROOF FAIL: %d check(s) failed: %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("PROOF OK: WARN holds low priority, HOLD holds ready work, and OK releases only governor-held cards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
