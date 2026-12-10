#!/usr/bin/env python3
"""Usage levels, fail-open reads, secret hygiene, and reversible governor parking."""
import datetime
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))

_TMP = tempfile.mkdtemp(prefix="crew-usage-tests-")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import module_env  # noqa: E402
module_env.pin(globals(), HERMES_HOME=os.path.join(_TMP, "home"))
module_env.pin(globals(), HERMES_BIN="/bin/false")
module_env.pin(globals(), KANBAN_DB=os.path.join(_TMP, "x.db"))
os.environ.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)

import crew_card  # noqa: E402
import crew_stop  # noqa: E402
import crew_usage  # noqa: E402
import kernel_board as K  # noqa: E402

NOW = 2_000_000_000.0
RESET = datetime.datetime.fromtimestamp(NOW + 3600, datetime.timezone.utc).isoformat()
RESET_EPOCH = NOW + 3600
SECRET = "test-only-credential-value"


def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


def meter(percent, reset=RESET, status="ok"):
    return {"status": status, "percent": float(percent), "resets_at": reset,
            "reset_epoch": crew_usage._reset_epoch(reset)}


class SettingsCase(unittest.TestCase):
    def setUp(self):
        self.cached = crew_usage._MONITOR
        crew_usage._MONITOR = None
        self.addCleanup(setattr, crew_usage, "_MONITOR", self.cached)
        for patcher in (mock.patch.object(crew_card, "config_value", return_value=None),
                        mock.patch.object(crew_card, "roles_defaults", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.settings = crew_usage.load_settings()

    def tearDown(self):
        crew_usage._MONITOR = None


GO_POOLS = {"allowance_pool": {"opencode-go": {"_default": "go", "free": ["muse-ember-1.1-free",
                                                                      "subq-savant-1.4-free"]}}}


class PoolGovernorTests(SettingsCase):
    """The governor parks by the card's effective allowance pool, not by level alone."""

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(crew_card, "roles_defaults", return_value=dict(GO_POOLS)),):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.home = tempfile.mkdtemp(prefix="crew-pool-home-", dir=_TMP)
        self.addCleanup(shutil.rmtree, self.home, True)
        self._env = dict(os.environ)
        os.environ["HERMES_HOME"] = self.home
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._env)

    def _profile(self, name, model):
        d = os.path.join(self.home, "profiles", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write("model: {default: %s, provider: opencode-go}\n" % model)
        return d

    def test_pool_parks_matrix(self):
        self.assertFalse(crew_usage.pool_parks("HOLD", "free"), "free pool runs on a spent allowance")
        self.assertFalse(crew_usage.pool_parks("WARN", "free"))
        self.assertTrue(crew_usage.pool_parks("WARN", "go"))
        self.assertTrue(crew_usage.pool_parks("HOLD", "go"))
        self.assertFalse(crew_usage.pool_parks("WARN", None), "unknown pool: fail safe at HOLD only")
        self.assertTrue(crew_usage.pool_parks("HOLD", None))
        self.assertFalse(crew_usage.pool_parks("OK", "go"))

    def test_card_pool_resolves_pin_then_profile_default(self):
        self._profile("free-prof", "muse-ember-1.1-free")
        self._profile("paid-prof", "deepseek-v4.1-flash")
        self.assertEqual("free", crew_card.card_pool("free-prof", "", ""))
        self.assertEqual("go", crew_card.card_pool("paid-prof", "", ""))
        self.assertEqual("free", crew_card.card_pool("paid-prof", "opencode-go", "subq-savant-1.4-free"),
                         "the card's own pin wins over the profile default")
        self.assertEqual("go", crew_card.card_pool("free-prof", "opencode-go", "glm-5.3"))
        self.assertIsNone(crew_card.card_pool("free-prof", "gemini", "gemini-3.6-flash"))
        self.assertIsNone(crew_card.card_pool("no-such-profile", "", ""))


class LevelTests(SettingsCase):
    def test_rolling_and_weekly_boundaries(self):
        later = iso(NOW + 7200)
        for window in ("rolling", "weekly"):
            for percent, expected in ((69, "OK"), (70, "WARN"), (89, "WARN"), (90, "HOLD")):
                with self.subTest(window=window, percent=percent):
                    meters = {"rolling": meter(0, later), "weekly": meter(0, later)}
                    meters[window] = meter(percent, RESET)
                    result = crew_usage.evaluate(meters, self.settings)
                    self.assertEqual(expected, result["level"])
                    self.assertEqual(expected, result["meters"][window]["level"])

    def test_overall_level_uses_the_worse_window_and_its_earliest_clearing_reset(self):
        later = iso(NOW + 7200)
        result = crew_usage.evaluate({"rolling": meter(90, RESET), "weekly": meter(80, later)}, self.settings)
        self.assertEqual("HOLD", result["level"])
        self.assertEqual(RESET, result["resets_at"])
        result = crew_usage.evaluate({"rolling": meter(75, RESET), "weekly": meter(95, later)}, self.settings)
        self.assertEqual("HOLD", result["level"])
        self.assertEqual(later, result["resets_at"])
        self.assertIn("weekly 95", result["reason"])

    def test_rate_limited_status_holds_and_monthly_is_only_informational(self):
        result = crew_usage.evaluate({
            "rolling": meter(10, status="rate-limited"), "weekly": meter(0),
            "monthly": meter(100)}, self.settings)
        self.assertEqual("HOLD", result["level"])
        self.assertEqual("INFO", result["meters"]["monthly"]["level"])
        clean = crew_usage.evaluate({"rolling": meter(0), "weekly": meter(0), "monthly": meter(100)}, self.settings)
        self.assertEqual("OK", clean["level"])

    def test_thresholds_come_from_settings(self):
        custom = crew_usage.load_settings({"rolling_warn": 11, "rolling_hold": 22,
                                           "weekly_warn": 33, "weekly_hold": 44})
        result = crew_usage.evaluate({"rolling": meter(15), "weekly": meter(40)}, custom)
        self.assertEqual("WARN", result["meters"]["rolling"]["level"])
        self.assertEqual("WARN", result["meters"]["weekly"]["level"])

    def test_endpoint_provider_and_off_switch_come_from_crew_config(self):
        values = {"usage_endpoint": "http://127.0.0.1/meter", "usage_provider": "other-provider",
                  "usage_credential": "other-row", "usage_governor": "off"}
        with mock.patch.object(crew_card, "config_value", side_effect=lambda key, **_kw: values.get(key)):
            loaded = crew_usage.load_settings()
        self.assertEqual("http://127.0.0.1/meter", loaded["endpoint"])
        self.assertEqual("other-provider", loaded["provider"])
        self.assertEqual("other-row", loaded["credential"])
        self.assertFalse(loaded["enabled"])


def payload(rolling=10, weekly=10, monthly=10, reset=RESET):
    def one(percent):
        return {"status": "ok", "percent": percent, "resetsAt": reset}
    return {"usage": {"rolling": one(rolling), "weekly": one(weekly), "monthly": one(monthly)}}


def monitor(payload_value=None, opener=None, loader=None, monotonic=None, **settings):
    seen = {}

    def default_opener(request, timeout=None):
        seen["authorization_ok"] = request.get_header("Authorization") == "Bearer " + SECRET
        seen["user_agent"] = request.get_header("User-agent")
        seen["timeout"] = timeout
        return io.BytesIO(json.dumps(payload_value or payload()).encode())

    return crew_usage.UsageMonitor(
        settings=dict({"cache_seconds": 0}, **settings),
        credential_loader=loader or (lambda _provider, _credential: SECRET),
        opener=opener or default_opener,
        monotonic=monotonic), seen


class MonitorTests(SettingsCase):
    def test_go_adapter_reads_the_documented_shape(self):
        mon, seen = monitor(payload(62, 31, 12))
        snap = mon.snapshot()
        self.assertTrue(snap["active"])
        self.assertEqual("OK", snap["level"])
        self.assertEqual(62.0, snap["meters"]["rolling"]["percent"])
        self.assertTrue(seen["authorization_ok"])
        self.assertEqual("crew-usage/0.11.1", seen["user_agent"])
        self.assertFalse(str(seen["user_agent"]).startswith("Python-urllib"))
        self.assertFalse(SECRET in json.dumps(snap))
        self.assertNotIn("Bearer", crew_usage.format_usage(snap))

    def test_custom_user_agent_setting_is_used(self):
        mon, seen = monitor(payload(), user_agent="crew-usage/custom")
        self.assertTrue(mon.snapshot()["active"])
        self.assertEqual("crew-usage/custom", seen["user_agent"])

    def test_timeout_http_error_and_garbage_json_fail_open(self):
        def timeout(_request, timeout=None):
            raise socket.timeout("slow")

        def http_error(_request, timeout=None):
            raise urllib.error.HTTPError("http://invalid/meter", 503, "down", None, None)

        def garbage(_request, timeout=None):
            return io.BytesIO(b"not json")

        cases = (("timeout", timeout), ("unavailable (HTTP 503)", http_error), ("unreadable", garbage))
        for word, opener in cases:
            with self.subTest(word=word):
                mon, _seen = monitor(opener=opener)
                snap = mon.snapshot()
                self.assertFalse(snap["active"])
                self.assertEqual("OK", snap["level"])
                self.assertIn(word, snap["note"])
                self.assertTrue(snap["note"])

    def test_malformed_meters_fail_open(self):
        bad = payload()
        bad["usage"]["rolling"]["percent"] = "plenty"
        mon, _seen = monitor(bad)
        snap = mon.snapshot()
        self.assertFalse(snap["active"])
        self.assertIn("unreadable", snap["note"])

    def test_errors_never_echo_the_credential(self):
        def opener(_request, timeout=None):
            raise RuntimeError("request failed with " + SECRET)

        def loader(_provider, _credential):
            raise RuntimeError(SECRET)

        for mon in (monitor(opener=opener)[0], monitor(loader=loader)[0]):
            snap = mon.snapshot()
            text = "\n".join([json.dumps(snap), crew_usage.format_usage(snap), crew_usage.report(snap)])
            self.assertFalse(SECRET in text)
            self.assertNotIn("Bearer", text)
            self.assertIn("fail open", text)

    def test_cache_is_honoured_for_sixty_seconds_and_the_notice_is_once(self):
        clock = [100.0]
        calls = []
        state = {"rolling": 10}

        def opener(_request, timeout=None):
            calls.append(1)
            return io.BytesIO(json.dumps(payload(state["rolling"], reset=iso(NOW + 3600))).encode())

        mon = crew_usage.UsageMonitor({"cache_seconds": 60}, lambda _p, _c: SECRET, opener,
                                      monotonic=lambda: clock[0])
        first = mon.snapshot()
        state["rolling"] = 80
        second = mon.snapshot()
        self.assertEqual(1, len(calls))
        self.assertEqual(10.0, second["meters"]["rolling"]["percent"])
        self.assertEqual("", second["notice"])
        clock[0] += 61
        third = mon.snapshot()
        self.assertEqual(2, len(calls))
        self.assertEqual(80.0, third["meters"]["rolling"]["percent"])
        self.assertTrue(first["notice"] or third["notice"])

    def test_pool_credential_prefers_the_configured_row_and_a_sole_row(self):
        def entry(row_id, key):
            return SimpleNamespace(id=row_id, runtime_api_key=key)

        class Pool:
            def __init__(self, rows):
                self.rows = rows

            def entries(self):
                return list(self.rows)

            def select(self):
                return self.rows[0]

        for rows, wanted, expected in (
                ((entry("oc_go", SECRET), entry("x", "other")), "oc_go", SECRET),
                ((entry("generated", SECRET),), "oc_go", SECRET),
                ((entry("a", "one"), entry("b", "two")), "oc_go", "")):
            fake = types.ModuleType("agent.credential_pool")
            fake.load_pool = lambda _provider, rows=rows: Pool(rows)
            with mock.patch.dict(sys.modules, {"agent.credential_pool": fake}):
                self.assertEqual(expected, crew_usage.pool_credential("other-provider", wanted))


class GovernorTests(SettingsCase):
    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(crew_card, "roles_defaults", return_value=dict(GO_POOLS)),):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.kb, self.conn, self.db = K.open_board(self.dir)
        self.addCleanup(self.conn.close)
        self.kbconn = K.kbc
        kernel = K.kernel_cli(self.db)
        real_run = subprocess.run

        def routed(argv, **kw):
            if "kanban" not in list(argv):
                return real_run(argv, **kw)
            rest = list(argv)[list(argv).index("kanban") + 1:]
            if rest[0] != "comment":
                return kernel(argv, **kw)
            with self.kbconn.connect_closing(Path(self.db)) as conn:
                ok = self.kb.add_comment(conn, rest[1], "crew-usage-governor", " ".join(rest[2:]))
            return SimpleNamespace(returncode=0 if ok else 1, stdout="ok", stderr="")

        for patcher in (mock.patch.object(crew_card.subprocess, "run", routed),
                        mock.patch.object(crew_stop, "KANBAN_DB", self.db)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, priority=0, status="ready"):
        cid = K.add_card(self.conn, status)
        self.conn.execute("update tasks set priority = ? where id = ?", (priority, cid))
        self.conn.commit()
        return cid

    def status(self, cid):
        return self.kb.get_task(self.conn, cid).status

    def events(self, cid):
        return [tuple(row) for row in self.conn.execute(
            "select kind, payload from task_events where task_id = ? order by id", (cid,))]

    def comments(self, cid):
        return [row[0] for row in self.conn.execute(
            "select body from task_comments where task_id = ? order by id", (cid,))]

    def meter_monitor(self, rolling=10, weekly=10, reset=RESET, opener=None):
        state = {"rolling": rolling, "weekly": weekly, "reset": reset}
        calls = []

        def live_opener(_request, timeout=None):
            calls.append(1)
            return io.BytesIO(json.dumps(payload(state["rolling"], state["weekly"], reset=state["reset"])).encode())

        mon = crew_usage.UsageMonitor({"cache_seconds": 0}, lambda _p, _c: SECRET, opener or live_opener)
        mon.calls = calls  # type: ignore[attr-defined]
        mon.state = state  # type: ignore[attr-defined]
        return mon

    def owner_park(self, cid):
        with crew_stop.on_db(self.db):
            word, out = crew_stop.park_card(cid, False)
        self.assertEqual("block", word, out)

    def pin(self, cid, model, provider):
        self.conn.execute("update tasks set model_override = ?, provider_override = ? where id = ?",
                          (model, provider, cid))
        self.conn.commit()

    def profile_model(self, name, model):
        d = os.path.join(_TMP, "home", "profiles", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write("model: {default: %s, provider: opencode-go}\n" % model)

    def test_hold_parks_only_ready_cards_and_ok_releases_only_governor_cards(self):
        high = self.add(10)
        low = self.add(0)
        running = self.add(0)
        self.kb.claim_task(self.conn, running, claimer="w")
        question = self.add(0, "blocked")
        owner = self.add(0)
        self.owner_park(owner)
        before_question, before_owner = self.events(question), self.events(owner)

        mon = self.meter_monitor(rolling=90)
        result = crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual({"parked"}, {a["action"] for a in result["actions"]})
        self.assertEqual(("blocked", "blocked", "running"),
                         (self.status(high), self.status(low), self.status(running)))
        self.assertEqual((before_question, before_owner), (self.events(question), self.events(owner)))
        for cid in (high, low):
            parked = crew_card.parked_by_usage(self.db, cid)
            self.assertIsNotNone(parked)
            self.assertTrue(parked["reason"].startswith("usage-hold until "))
            self.assertIn("rolling 90", parked["reason"])
            self.assertTrue(crew_card.parked_by_owner(self.db, cid))
            self.assertTrue(any("crew usage governor" in body and "rolling 90" in body
                                for body in self.comments(cid)))
        self.assertFalse(any(SECRET in body for cid in (high, low) for body in self.comments(cid)))

        mon.state["rolling"] = 10
        result = crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual({"released"}, {a["action"] for a in result["actions"]})
        self.assertEqual(("ready", "ready", "running"),
                         (self.status(high), self.status(low), self.status(running)))
        self.assertIsNone(crew_card.parked_by_usage(self.db, high))
        self.assertEqual((before_question, before_owner), (self.events(question), self.events(owner)))

    def test_warn_holds_low_priority_and_hold_clears_high_priority_first(self):
        low = self.add(0)
        high = self.add(10)
        # WARN parks only a known paid pool: pin both cards paid so the priority rule is what decides.
        self.pin(low, "deepseek-v4.1-flash", "opencode-go")
        self.pin(high, "deepseek-v4.1-flash", "opencode-go")
        mon = self.meter_monitor(rolling=70)
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("blocked", self.status(low))
        self.assertEqual("ready", self.status(high))
        self.assertTrue(crew_card.parked_by_usage(self.db, low)["reason"].startswith("usage-warn until "))

        mon.state["rolling"] = 95
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual(("blocked", "blocked"), (self.status(low), self.status(high)))

        mon.state["rolling"] = 75
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("blocked", self.status(low))
        self.assertEqual("ready", self.status(high))

        mon.state["rolling"] = 10
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("ready", self.status(low))

    def test_a_passed_reset_releases_even_if_the_cached_meter_still_says_hold(self):
        card = self.add(0)
        mon = self.meter_monitor(rolling=99)
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("blocked", self.status(card))
        crew_usage.govern(monitor=mon, now=RESET_EPOCH + 1)
        self.assertEqual("ready", self.status(card))

    def test_hold_never_parks_a_free_pinned_card_but_parks_a_paid_one(self):
        free = self.add(0)
        self.pin(free, "muse-ember-1.1-free", "opencode-go")
        paid = self.add(0)
        self.pin(paid, "deepseek-v4.1-flash", "opencode-go")
        crew_usage.govern(monitor=self.meter_monitor(rolling=95), now=NOW)
        self.assertEqual("ready", self.status(free), "a free-pool card runs on a spent allowance")
        self.assertEqual("blocked", self.status(paid))

    def test_pool_resolution_falls_back_to_the_assignee_profile_model(self):
        self.profile_model("free-prof", "muse-ember-1.1-free")
        self.profile_model("paid-prof", "deepseek-v4.1-flash")
        free = K.add_card(self.conn, "ready", assignee="free-prof")
        paid = K.add_card(self.conn, "ready", assignee="paid-prof")
        crew_usage.govern(monitor=self.meter_monitor(rolling=95), now=NOW)
        self.assertEqual("ready", self.status(free))
        self.assertEqual("blocked", self.status(paid))

    def test_unknown_pool_parks_at_hold_only(self):
        card = self.add(0)
        self.pin(card, "mystery-1", "mystery-provider")
        mon = self.meter_monitor(rolling=70)
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("ready", self.status(card), "an unknown pool is not parked at WARN")
        mon.state["rolling"] = 95
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("blocked", self.status(card), "an unknown pool is fail-safe at HOLD")

    def test_off_switch_makes_no_meter_call_and_releases_only_governor_cards(self):
        card = self.add(0)
        owner = self.add(0)
        self.owner_park(owner)
        before = self.events(owner)
        calls = []
        mon = crew_usage.UsageMonitor({"usage_governor": "off", "cache_seconds": 0},
                                      lambda _p, _c: SECRET,
                                      lambda _r, timeout=None: calls.append(1))
        result = crew_usage.govern(monitor=mon, now=NOW)
        self.assertFalse(result["snapshot"]["enabled"])
        self.assertEqual([], calls)
        self.assertEqual("ready", self.status(card))
        self.assertEqual(before, self.events(owner))

        hold = self.meter_monitor(rolling=95)
        crew_usage.govern(monitor=hold, now=NOW)
        self.assertEqual("blocked", self.status(card))
        crew_usage.govern(monitor=mon, now=NOW)
        self.assertEqual("ready", self.status(card))
        self.assertEqual(before, self.events(owner))

    def test_a_failing_meter_fails_open_and_releases_its_own_holds(self):
        card = self.add(0)
        crew_usage.govern(monitor=self.meter_monitor(rolling=95), now=NOW)
        self.assertEqual("blocked", self.status(card))

        def opener(_request, timeout=None):
            raise socket.timeout("slow")

        result = crew_usage.govern(monitor=self.meter_monitor(opener=opener), now=NOW)
        self.assertIn("timeout", result["snapshot"]["note"])
        self.assertEqual("ready", self.status(card))

    def test_status_and_cli_show_the_meters_without_changing_cards(self):
        card = self.add(0)
        mon = self.meter_monitor(rolling=62, weekly=31)
        crew_usage._MONITOR = mon
        text = crew_card.status_text()
        self.assertIn("usage: rolling 62%", text)
        self.assertIn("weekly 31%", text)
        self.assertIn("level OK", text)
        self.assertEqual("ready", self.status(card))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = crew_card.run_command(SimpleNamespace(cmd="usage"))
        self.assertEqual(0, rc)
        self.assertIn("usage: rolling 62%", out.getvalue())
        self.assertEqual("ready", self.status(card))


def _load_plugin():
    spec = importlib.util.spec_from_file_location("crew_usage_plugin_under_test", str(REPO / "__init__.py"))
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


class PluginWiringTests(unittest.TestCase):
    def test_usage_command_and_dispatch_hook_are_registered(self):
        plugin = _load_plugin()
        commands, hooks = [], []

        class Context:
            def register_command(self, name, **_kw):
                commands.append(name)

            def register_hook(self, name, fn):
                hooks.append((name, fn.__name__))

            def register_skill(self, *_args, **_kw):
                pass

        with mock.patch.object(plugin, "_load_script", return_value=SimpleNamespace(register_tools=lambda _ctx: None)):
            plugin.register(Context())
        self.assertIn("crew-usage", commands)
        self.assertIn(("on_kanban_dispatch_tick", "crew_usage_tick"), hooks)
        self.assertLess(hooks.index(("on_kanban_dispatch_tick", "crew_usage_tick")),
                        hooks.index(("on_kanban_dispatch_tick", "crew_tick")))

    def test_usage_command_is_read_only(self):
        plugin = _load_plugin()
        with mock.patch.object(plugin, "_usage_tool", return_value=crew_usage):
            self.assertEqual("Usage: /crew-usage", plugin._cmd_usage("extra"))


if __name__ == "__main__":
    unittest.main()
