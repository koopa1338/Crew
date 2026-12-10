#!/usr/bin/env python3
"""crew_card.resolve_board(): which board a crew call acts on, and the places that follow it.

Order: a HERMES_KANBAN_DB / KANBAN_DB pin, then an explicit board (argument, on_board(), CREW_BOARD), then - only
outside a dispatched run - the owner's Hermes project for the folder (its bound board, else a board whose
board.json names the project), then Hermes's own current board. Also: board_db_path() and the coordinator's
board_db() under HERMES_KANBAN_HOME, find_card_board() across boards, `--board` on every `hermes kanban` call,
and the intake hook recording the origin on the board a kanban_create named.

Every board, projects.db and HERMES_HOME is a throwaway; no `hermes` CLI runs and no live board is read.
"""
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
os.environ.setdefault("HERMES_BIN", "/bin/false")

import crew_card  # noqa: E402
import crew_coordinator  # noqa: E402

CLEARED = ("HERMES_KANBAN_DB", "KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "CREW_BOARD",
           "CREW_OWNER_PROFILE", "CREW_COORDINATOR_TURN", "HERMES_DELEGATED_CHILD_CONTEXT",
           "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID")

BODY = """Role: worker
Budget: 500000
Route: none
GOAL: Ship the status page
Artifact: a static page
Lands at: /srv/status/index.html
For: the on-call team
Done when: the page answers 200 with the word OK
proof command: curl -fsS http://127.0.0.1:8081/ | grep -q OK
"""


def make_db(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        "create table if not exists tasks (id text primary key, title text, status text, assignee text, body text,"
        " model_override text, provider_override text, created_by text, created_at integer);"
        "create table if not exists task_events (id integer primary key autoincrement, task_id text, run_id text,"
        " kind text, payload text, created_at integer);")
    conn.commit()
    conn.close()
    return path


class BoardCase(unittest.TestCase):
    """A throwaway home that is also the kanban home: the default board, live boards alpha and beta, an archived
    board gone, and the owner's projects.db. Hermes's own resolver is reported absent, so `current` is the
    crew-side mirror of it and the result does not depend on this host's hermes_cli."""

    def setUp(self):
        self._env = dict(os.environ)
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="crew-board-resolve-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        for k in CLEARED:
            os.environ.pop(k, None)
        os.environ.update(HERMES_HOME=self.home, HERMES_KANBAN_HOME=self.home)
        self.addCleanup(self.restore_env)
        self.default_db = make_db(os.path.join(self.home, "kanban.db"))
        self.alpha_db = self.board("alpha")
        self.beta_db = self.board("beta")
        self.gone_db = self.board("gone", archived=True)
        self.proj = os.path.join(self.home, "work", "proj")
        os.makedirs(os.path.join(self.proj, "sub"))
        bare = mock.patch.object(crew_card, "_hermes_kanban_db_path", return_value=None)
        bare.start()
        self.addCleanup(bare.stop)

    def restore_env(self):
        os.environ.clear()
        os.environ.update(self._env)

    def board(self, slug, archived=False, project_id=None):
        b_dir = os.path.join(self.home, "kanban", "boards", slug)
        db = make_db(os.path.join(b_dir, "kanban.db"))
        meta = {"name": slug, "archived": archived}
        if project_id:
            meta["project_id"] = project_id
        with open(os.path.join(b_dir, "board.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        return db

    def project(self, pid, folder, board_slug=None, archived=0, home=None):
        path = os.path.join(home or self.home, "projects.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            "create table if not exists projects (id text primary key, slug text, name text, board_slug text,"
            " primary_path text, created_at integer, archived integer not null default 0);"
            "create table if not exists project_folders (project_id text, path text, label text,"
            " is_primary integer default 0, added_at integer, primary key (project_id, path));")
        conn.execute("insert into projects values (?,?,?,?,?,?,?)",
                     (pid, pid, pid, board_slug, folder, int(time.time()), archived))
        conn.execute("insert into project_folders values (?,?,?,?,?)", (pid, folder, "", 1, int(time.time())))
        conn.commit()
        conn.close()

    def card(self, db, cid, status="ready", body=BODY):
        conn = sqlite3.connect(db)
        conn.execute("insert into tasks (id, title, status, assignee, body) values (?,?,?,?,?)",
                     (cid, "card " + cid, status, "crew-worker", body))
        conn.commit()
        conn.close()

    def events(self, db, cid):
        conn = sqlite3.connect(db)
        rows = conn.execute("select kind from task_events where task_id = ? order by id", (cid,)).fetchall()
        conn.close()
        return [r[0] for r in rows]

    def assertSamePath(self, want, got):
        self.assertIsNotNone(got)
        self.assertEqual(os.path.normcase(os.path.realpath(want)), os.path.normcase(os.path.realpath(got)))


class ResolveOrderTests(BoardCase):
    def test_a_pin_wins_over_explicit_board_and_project(self):
        pinned = make_db(os.path.join(self.home, "pinned.db"))
        self.project("p1", self.proj, "alpha")
        os.environ["CREW_BOARD"] = "beta"
        os.environ["HERMES_KANBAN_DB"] = pinned
        slug, db, source = crew_card.resolve_board(cwd=self.proj, board="beta")
        self.assertEqual("pin", source)
        self.assertSamePath(pinned, db)
        self.assertSamePath(pinned, crew_card.kanban_db())
        self.assertEqual([], crew_card.board_argv())          # the subprocess inherits the pin itself

    def test_an_explicit_board_wins_over_the_project(self):
        self.project("p1", self.proj, "alpha")
        self.assertEqual(("beta", self.beta_db, "explicit"), crew_card.resolve_board(cwd=self.proj, board="beta"))
        with crew_card.on_board("beta"):
            self.assertEqual("beta", crew_card.resolve_board(cwd=self.proj)[0])
            self.assertEqual(["--board", "beta"], crew_card.board_argv())
        self.assertEqual("alpha", crew_card.resolve_board(cwd=self.proj)[0])   # the scope ends with the block
        os.environ["CREW_BOARD"] = "beta"
        self.assertEqual(("beta", "explicit"), crew_card.resolve_board(cwd=self.proj)[::2])
        with self.assertRaises(ValueError):
            crew_card.resolve_board(board="../escape")

    def test_the_project_binding_picks_the_bound_board(self):
        self.project("p1", self.proj, "alpha")
        self.assertEqual(("alpha", self.alpha_db, "project"), crew_card.resolve_board(cwd=self.proj))
        self.assertEqual("alpha", crew_card.resolve_board(cwd=os.path.join(self.proj, "sub"))[0])
        self.assertEqual("current", crew_card.resolve_board(cwd=self.proj + "-other")[2])   # a sibling, not a child
        self.assertEqual(("default", self.default_db, "current"), crew_card.resolve_board(cwd=self.home))
        self.project("p2", os.path.join(self.proj, "sub"), "beta")      # the deepest folder wins
        self.assertEqual("beta", crew_card.resolve_board(cwd=os.path.join(self.proj, "sub"))[0])
        self.assertEqual("alpha", crew_card.resolve_board(cwd=self.proj)[0])
        with mock.patch.object(os, "getcwd", return_value=self.proj):
            self.assertSamePath(self.alpha_db, crew_card.kanban_db())
            self.assertEqual(["--board", "alpha"], crew_card.board_argv())

    def test_an_archived_or_missing_bound_board_falls_through(self):
        self.project("p1", self.proj, "gone")
        self.assertEqual(("default", "current"), crew_card.resolve_board(cwd=self.proj)[::2])
        self.project("p2", os.path.join(self.proj, "sub"), "nope")
        self.assertEqual(("default", "current"), crew_card.resolve_board(cwd=os.path.join(self.proj, "sub"))[::2])
        self.board("beta", project_id="p2")                    # a board.json naming the project is the next step
        self.assertEqual(("beta", "project-board"), crew_card.resolve_board(cwd=os.path.join(self.proj, "sub"))[::2])
        self.board("gone", archived=True, project_id="p1")      # never an archived one
        self.assertEqual("current", crew_card.resolve_board(cwd=self.proj)[2])

    def test_an_archived_project_is_no_binding(self):
        self.project("p1", self.proj, "alpha", archived=1)
        self.assertEqual("current", crew_card.resolve_board(cwd=self.proj)[2])

    def test_a_dispatched_run_skips_the_project_lookup(self):
        self.project("p1", self.proj, "alpha")
        os.environ["HERMES_KANBAN_TASK"] = "t_worker"
        with mock.patch.object(crew_card, "_project_rows", side_effect=AssertionError("no project lookup")):
            self.assertEqual(("default", self.default_db, "current"), crew_card.resolve_board(cwd=self.proj))
        self.card(self.beta_db, "t_b")
        self.assertIsNone(crew_card.card_home_board("t_b"))   # nor a search of other boards

    def test_the_owner_profiles_projects_db_is_read_not_the_role_profiles(self):
        owner = os.path.join(self.home, "profiles", "boss")
        os.makedirs(owner)
        self.project("p1", self.proj, "alpha", home=owner)
        role = os.path.join(self.home, "profiles", "crew-worker")
        os.makedirs(role)
        self.project("p9", self.proj, "beta", home=role)        # a role profile's own binding is not the owner's
        os.environ["HERMES_HOME"] = role
        os.environ["CREW_OWNER_PROFILE"] = "boss"
        self.assertEqual(("alpha", "project"), crew_card.resolve_board(cwd=self.proj)[::2])
        with open(os.path.join(owner, "projects.db"), "rb") as fh:
            before = fh.read()
        crew_card.resolve_board(cwd=self.proj)
        with open(os.path.join(owner, "projects.db"), "rb") as fh:
            self.assertEqual(before, fh.read())                # read-only: no schema setup, no write


class BoardPathTests(BoardCase):
    def test_board_db_path_follows_the_kanban_home(self):
        self.assertSamePath(self.default_db, crew_card.board_db_path("default"))
        self.assertSamePath(self.default_db, crew_card.board_db_path())
        self.assertSamePath(self.alpha_db, crew_card.board_db_path("Alpha"))
        self.assertIsNone(crew_card.board_db_path("../escape"))

    def test_the_coordinator_respects_hermes_kanban_home(self):
        other = os.path.realpath(tempfile.mkdtemp(prefix="crew-kanban-home-"))
        self.addCleanup(shutil.rmtree, other, True)
        os.environ["HERMES_KANBAN_HOME"] = other
        self.assertEqual(os.path.join(other, "kanban", "boards", "alpha", "kanban.db"),
                         crew_coordinator.board_db("alpha"))
        self.assertEqual(os.path.join(other, "kanban.db"), crew_coordinator.board_db())
        self.assertEqual(os.path.join(other, "kanban.db"), crew_coordinator.board_db("default"))
        self.assertEqual("", crew_coordinator.board_db("../escape"))
        os.environ["HERMES_KANBAN_DB"] = self.beta_db          # a pin still wins, as before
        self.assertEqual(self.beta_db, crew_coordinator.board_db("alpha"))


class FindCardTests(BoardCase):
    def test_find_card_board_searches_every_live_board(self):
        self.card(self.default_db, "t_d")
        self.card(self.alpha_db, "t_a")
        self.card(self.beta_db, "t_b")
        self.card(self.gone_db, "t_g")
        self.assertEqual(["default", "alpha", "beta"], crew_card.live_boards())
        self.assertEqual("default", crew_card.find_card_board("t_d"))
        self.assertEqual("alpha", crew_card.find_card_board("t_a"))
        self.assertEqual("beta", crew_card.find_card_board("t_b"))
        self.assertIsNone(crew_card.find_card_board("t_g"))    # an archived board is not searched
        self.assertIsNone(crew_card.find_card_board("t_none"))

    def test_a_card_on_another_board_is_found_and_acted_on_there(self):
        self.card(self.beta_db, "t_b", status="blocked")
        self.assertEqual("beta", crew_card.card_home_board("t_b"))
        self.assertEqual("t_b", crew_card.card_row("t_b")[0])
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "unblocked t_b", "")
        with mock.patch.object(crew_card.subprocess, "run", side_effect=run):
            ok, _ = crew_card.unstuck_card("t_b")
            crew_card._kanban(["show", "t_x"])
        self.assertTrue(ok)
        self.assertEqual(["kanban", "--board", "beta", "unblock", "t_b"], calls[0][1:])
        self.assertEqual(["kanban", "show", "t_x"], calls[1][1:])           # outside the card's scope: no flag
        with crew_card.on_board("beta"):
            self.assertIn("--board", crew_card.create_card("t", BODY, "crew-worker", dry_run=True)["argv"])
        self.assertNotIn("--board", crew_card.create_card("t", BODY, "crew-worker", dry_run=True)["argv"])

    def test_a_proof_question_is_read_and_answered_on_the_cards_board(self):
        self.card(self.beta_db, "t_b", status="blocked")
        conn = sqlite3.connect(self.beta_db)
        conn.execute("insert into task_events (task_id, kind, payload, created_at) values (?,?,?,?)",
                     ("t_b", "crew_decision", json.dumps({"decision": "ask_owner", "proof_ask": {
                         "kind": "rescope", "proposed": "true"}}), int(time.time())))
        conn.commit()
        conn.close()
        self.assertEqual("rescope", crew_card.pending_proof_ask("t_b")["kind"])
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(crew_card.subprocess, "run", side_effect=run):
            crew_card.owner_proof_answer("t_b")
        self.assertIn("proof_confirm", self.events(self.beta_db, "t_b"))
        self.assertEqual([], self.events(self.default_db, "t_b"))
        self.assertTrue(calls and all(c[1:4] == ["kanban", "--board", "beta"] for c in calls), calls)

    def test_a_pin_never_reaches_another_board(self):
        self.card(self.beta_db, "t_b")
        os.environ["HERMES_KANBAN_DB"] = self.default_db
        self.assertIsNone(crew_card.card_home_board("t_b"))
        self.assertIsNone(crew_card.card_row("t_b"))


def load_plugin():
    spec = importlib.util.spec_from_file_location("crew_plugin_board_resolve_test", str(REPO / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class IntakeBoardTests(BoardCase):
    def setUp(self):
        super().setUp()
        os.environ["CREW_ROUTER_PLUGIN"] = os.path.join(self.home, "no-router")
        self.plug = load_plugin()
        self.plug._session_origin = lambda: ""
        self.dropped = []
        self.plug._drop_kernel_subscription = lambda cid, db=None: self.dropped.append((cid, db)) or True
        hermes_absent = mock.patch.object(crew_card, "hermes_kb", side_effect=RuntimeError("no hermes_cli"))
        hermes_absent.start()
        self.addCleanup(hermes_absent.stop)
        tool = self.plug._card_tool
        self.plug._card_tool = lambda: self.bare(tool())

    def bare(self, tool):
        tool._hermes_kanban_db_path = lambda: None             # the plugin loads its own copy of crew_card
        return tool

    def guard(self, **extra):
        args = dict({"title": "Status page", "assignee": "crew-worker", "body": BODY}, **extra)
        return self.plug.crew_tool_guard(tool_name="kanban_create", args=args, session_id="S1", turn_id="T1")

    def created(self, db, body):
        self.card(db, "t_new1", body=body)
        return json.dumps({"ok": True, "task_id": "t_new1", "status": "ready"})

    def test_kanban_create_with_another_board_records_the_origin_there(self):
        self.plug.crew_intake_preload(user_message="/crew put up a status page", session_id="S1", turn_id="T1")
        res = self.guard(board="beta")
        self.assertEqual("modify", res["action"])
        self.assertNotIn("board", res["args"])                 # the model's board stands
        result = self.created(self.beta_db, res["args"]["body"])
        self.plug.crew_open_hook(tool_name="kanban_create", args={"title": "Status page", "board": "beta"},
                                 result=result, session_id="S1")
        self.assertIn("origin", self.events(self.beta_db, "t_new1"))
        self.assertEqual([], self.events(self.default_db, "t_new1"))
        self.assertEqual("t_new1", self.dropped[0][0])
        self.assertSamePath(self.beta_db, self.dropped[0][1])
        self.assertEqual(crew_card.proof_cmd(BODY), crew_card.proof_cmd(res["args"]["body"]))

    def test_kanban_create_without_a_board_lands_on_the_projects_board(self):
        self.project("p1", self.proj, "alpha")
        self.plug.crew_intake_preload(user_message="/crew put up a status page", session_id="S1", turn_id="T1")
        with mock.patch.object(os, "getcwd", return_value=self.proj):
            res = self.guard()
            self.assertEqual("alpha", res["args"].get("board"))
            result = self.created(self.alpha_db, res["args"]["body"])
            self.plug.crew_open_hook(tool_name="kanban_create", args={"title": "Status page"}, result=result,
                                     session_id="S1")
        self.assertIn("origin", self.events(self.alpha_db, "t_new1"))
        self.assertSamePath(self.alpha_db, self.dropped[0][1])

    def test_no_board_is_added_when_crew_and_hermes_agree(self):
        self.plug.crew_intake_preload(user_message="/crew put up a status page", session_id="S1", turn_id="T1")
        self.assertNotIn("board", self.guard()["args"])

    def test_a_gateway_chat_never_takes_the_board_from_its_process_folder(self):
        self.project("p1", self.proj, "alpha")
        self.plug.crew_intake_preload(user_message="/crew put up a status page", session_id="S1", turn_id="T1")
        for surface in ("telegram", "desktop"):
            with mock.patch.object(os, "getcwd", return_value=self.proj), \
                    mock.patch.dict(os.environ, {"HERMES_SESSION_PLATFORM": surface}):
                res = self.guard()
            self.assertEqual("modify", res["action"], res)
            self.assertNotIn("board", res["args"])
        with mock.patch.object(os, "getcwd", return_value=self.proj), \
                mock.patch.dict(os.environ, {"HERMES_SESSION_PLATFORM": "telegram", "CREW_BOARD": "beta"}):
            self.assertEqual("beta", self.guard()["args"].get("board"))
        with mock.patch.object(os, "getcwd", return_value=self.proj), \
                mock.patch.dict(os.environ, {"HERMES_SESSION_SOURCE": "cli"}):
            self.assertEqual("alpha", self.guard()["args"].get("board"))

    def test_a_malformed_or_dead_board_from_the_model_gets_its_own_refusal(self):
        self.plug.crew_intake_preload(user_message="/crew put up a status page", session_id="S1", turn_id="T1")
        for bad, words in (("../escape", "not a valid board name"), ("gone", "not a live board"),
                           ("nope", "not a live board")):
            res = self.guard(board=bad)
            self.assertEqual("block", res["action"])
            self.assertIn(words, res["message"])
            self.assertNotIn("contract incomplete", res["message"])
            self.assertNotIn("Ask the owner", res["message"])


class PinAndExplicitTests(BoardCase):
    def test_a_pin_naming_a_missing_file_stays_the_pin_and_never_reaches_the_project(self):
        self.project("p1", self.proj, "alpha")
        missing = os.path.join(self.home, "not-yet.db")
        for var in ("HERMES_KANBAN_DB", "KANBAN_DB"):
            os.environ[var] = missing
            with mock.patch.object(crew_card, "_project_rows", side_effect=AssertionError("no project lookup")):
                self.assertEqual(("default", missing, "pin"), crew_card.resolve_board(cwd=self.proj))
                self.assertIsNone(crew_card.kanban_db())
                self.assertEqual([], crew_card.board_argv())
            os.environ.pop(var)
        self.assertEqual("project", crew_card.resolve_board(cwd=self.proj)[2])

    def test_an_explicit_board_that_is_not_live_is_refused(self):
        for slug in ("gone", "nope"):
            os.environ["CREW_BOARD"] = slug
            with self.assertRaises(ValueError) as ctx:
                crew_card.resolve_board()
            self.assertIn("no live board", str(ctx.exception))
            os.environ["HERMES_KANBAN_TASK"] = "t_w"
            with self.assertRaises(ValueError):
                crew_card.resolve_board()
            os.environ.pop("HERMES_KANBAN_TASK")
        with self.assertRaises(ValueError):
            crew_card.resolve_board(board="gone")
        os.environ.pop("CREW_BOARD")
        self.assertEqual("explicit", crew_card.resolve_board(board="default")[2])

    def test_a_bad_crew_board_does_not_break_the_import_of_stop_or_heal(self):
        for value in ("../escape", "gone"):
            env = dict(os.environ, CREW_BOARD=value, HERMES_BIN="/bin/false")
            for mod in ("crew_stop", "crew_heal"):
                done = subprocess.run([sys.executable, "-c", "import %s; print(%s.KANBAN_DB)" % (mod, mod)],
                                      cwd=str(REPO / "scripts"), env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, done.returncode, (mod, value, done.stderr[-400:]))
                self.assertTrue(done.stdout.strip().endswith("kanban.db"), done.stdout)
        os.environ["CREW_BOARD"] = "gone"
        self.assertIsNone(crew_card.safe_kanban_db())
        os.environ.pop("CREW_BOARD")

    def test_pin_refusal_allows_only_the_pinned_file(self):
        self.assertEqual("", crew_card.pin_refusal("beta", True))
        os.environ["HERMES_KANBAN_DB"] = self.alpha_db
        self.assertIn("pinned", crew_card.pin_refusal(None, True))
        self.assertIn("pinned", crew_card.pin_refusal("beta"))
        self.assertIn("pinned", crew_card.pin_refusal("default"))
        self.assertEqual("", crew_card.pin_refusal("alpha"))
        self.assertEqual("", crew_card.pin_refusal())
        os.environ["HERMES_KANBAN_DB"] = make_db(os.path.join(self.home, "proof", "kanban.db"))
        self.assertIn("pinned", crew_card.pin_refusal("default"))


if __name__ == "__main__":
    unittest.main()
