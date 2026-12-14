#!/usr/bin/env python3
"""The provider-independent ledger meter and the Anthropic rate-limit meter (crew_usage adapters)."""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("HERMES_BIN", "/bin/false")

import module_env  # noqa: E402

module_env.pin(globals(), HERMES_HOME=tempfile.mkdtemp(prefix="crew-usage-adapters-"))

import crew_usage  # noqa: E402

NOW = 1_800_000_000.0
HOUR = 3600.0


def store(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("create table sessions (id text, started_at real, ended_at real, input_tokens int, output_tokens int, "
                 "cache_read_tokens int, cache_write_tokens int, estimated_cost_usd real, actual_cost_usd real, "
                 "billing_provider text)")
    for i, (ago, tokens, usd, provider) in enumerate(rows):
        conn.execute("insert into sessions values (?,?,?,?,?,?,?,?,?,?)",
                     ("s%d" % i, NOW - ago - 60, NOW - ago, tokens, 0, 0, 0, usd, None, provider))
    conn.commit()
    conn.close()
    return path


def config(**kw):
    c = crew_usage.load_settings({"adapter": "ledger"})
    c.update(kw)
    return c


class LedgerTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="crew-ledger-")
        self.dbs = [store(os.path.join(d, "a.db"), [(1 * HOUR, 40_000, 0.5, "anthropic"),
                                                     (30 * HOUR, 100_000, 2.0, "anthropic")]),
                    store(os.path.join(d, "b.db"), [(2 * HOUR, 20_000, 0.25, "Anthropic"),
                                                     (3 * HOUR, 500_000, 9.0, "other")])]
        self.ledger = crew_usage.LedgerAdapter(dbs=self.dbs, now=lambda: NOW)

    def test_windows_sum_every_store_and_filter_on_the_provider(self):
        m = self.ledger.read(config(provider="anthropic", rolling_tokens=100_000, weekly_tokens=400_000))
        self.assertEqual(60.0, m["rolling"]["percent"])            # 40k + 20k of 100k inside 5h
        self.assertEqual(40.0, m["weekly"]["percent"])             # + the 100k from 30h ago
        self.assertAlmostEqual(NOW - 2 * HOUR + 5 * HOUR, m["rolling"]["reset_epoch"])
        self.assertEqual("ok", m["rolling"]["status"])

    def test_the_higher_of_the_token_and_usd_caps_counts_and_no_provider_means_everything(self):
        m = self.ledger.read(config(rolling_tokens=10_000_000, rolling_usd=10.0))
        self.assertEqual(97.5, m["rolling"]["percent"])            # 9.75 USD of 10 across every provider

    def test_a_window_without_a_cap_is_not_reported_and_no_cap_at_all_is_uncapped(self):
        self.assertEqual(["weekly"], list(self.ledger.read(config(weekly_usd=100.0))))
        with self.assertRaises(crew_usage.LedgerUncapped):
            self.ledger.read(config())

    def test_the_monitor_needs_no_credential_and_holds_at_the_cap(self):
        crew_usage.ADAPTERS["ledger-test"] = self.ledger
        self.addCleanup(crew_usage.ADAPTERS.pop, "ledger-test", None)
        mon = crew_usage.UsageMonitor({"adapter": "ledger-test", "provider": "anthropic", "rolling_tokens": 60_000,
                                       "cache_seconds": 0}, credential_loader=lambda *_: self.fail("key read"))
        snap = mon.snapshot()
        self.assertTrue(snap["active"])
        self.assertEqual("HOLD", snap["level"])
        self.assertNotIn("weekly", snap["meters"])
        uncapped = crew_usage.UsageMonitor({"adapter": "ledger-test", "cache_seconds": 0}).snapshot()
        self.assertFalse(uncapped["active"])
        self.assertIn("no usage caps set", uncapped["note"])


def headers(used, limit=1000, reset="2027-01-15T10:00:00Z", name="tokens"):
    return {"anthropic-ratelimit-%s-limit" % name: str(limit),
            "anthropic-ratelimit-%s-remaining" % name: str(limit - used),
            "anthropic-ratelimit-%s-reset" % name: reset}


class FakeClient:
    def __init__(self, hdrs=None, error=None):
        self.calls = []

        def create(**kw):
            self.calls.append(kw)
            if error:
                raise error
            return SimpleNamespace(headers=hdrs)

        self.messages = SimpleNamespace(with_raw_response=SimpleNamespace(create=create))


class AnthropicTests(unittest.TestCase):
    def test_the_most_used_limit_is_the_rolling_meter(self):
        h = dict(headers(100), **headers(80, limit=100, reset="2027-01-15T10:01:00Z", name="requests"))
        m = crew_usage.anthropic_meter(h)
        self.assertEqual((80.0, "2027-01-15T10:01:00Z"), (m["percent"], m["resets_at"]))
        with self.assertRaises(ValueError):
            crew_usage.anthropic_meter({"content-type": "application/json"})

    def test_a_probe_reads_the_headers_with_a_one_token_request(self):
        client = FakeClient(headers(950))
        ad = crew_usage.AnthropicAdapter(client_factory=lambda key, cfg: client,
                                         ledger=crew_usage.LedgerAdapter(dbs=[], now=lambda: NOW))
        m = ad.read(config(adapter="anthropic"), "sk-test")
        self.assertEqual(95.0, m["rolling"]["percent"])
        self.assertNotIn("weekly", m)
        self.assertEqual((1, "claude-haiku-5-5"), (client.calls[0]["max_tokens"], client.calls[0]["model"]))

    def test_a_429_is_rate_limited_and_weekly_comes_from_the_ledger(self):
        err = Exception("429")
        err.status_code, err.response = 429, SimpleNamespace(headers=headers(1000))
        ad = crew_usage.AnthropicAdapter(client_factory=lambda key, cfg: FakeClient(error=err),
                                         ledger=crew_usage.LedgerAdapter(dbs=[], now=lambda: NOW))
        m = ad.read(config(adapter="anthropic", weekly_tokens=1000), "sk-test")
        self.assertEqual("rate-limited", m["rolling"]["status"])
        self.assertEqual(0.0, m["weekly"]["percent"])
        other = Exception("500")
        other.status_code = 500
        bad = crew_usage.AnthropicAdapter(client_factory=lambda key, cfg: FakeClient(error=other))
        with self.assertRaises(Exception):
            bad.read(config(adapter="anthropic"), "sk-test")

    def test_a_bare_429_and_an_oauth_token_are_unreadable_never_a_hold(self):
        bare = Exception("429")
        bare.status_code, bare.response = 429, SimpleNamespace(headers={})
        called = []
        ad = crew_usage.AnthropicAdapter(client_factory=lambda key, cfg: called.append(1) or FakeClient(error=bare))
        with self.assertRaises(ValueError):
            ad.read(config(adapter="anthropic"), "sk-test")
        called.clear()
        with self.assertRaises(ValueError):
            ad.read(config(adapter="anthropic"), "sk-ant-oat01-x")
        self.assertEqual([], called, "an OAuth token is never sent as an API probe")

    def test_both_adapters_ship_registered(self):
        self.assertEqual({"hermes", "ledger", "anthropic"}, set(crew_usage.ADAPTERS) & {"hermes", "ledger", "anthropic"})
        self.assertFalse(crew_usage.ADAPTERS["ledger"].needs_credential)
        self.assertFalse(crew_usage.ADAPTERS["hermes"].needs_credential)
        self.assertEqual("hermes", crew_usage.DEFAULT_SETTINGS["adapter"])


def window(label, pct, scope="account", hours=2):
    import datetime
    reset = datetime.datetime.fromtimestamp(NOW + hours * HOUR, datetime.timezone.utc)
    return SimpleNamespace(label=label, used_percent=pct, reset_at=reset, scope=scope)


class HermesAccountTests(unittest.TestCase):
    def snap(self, windows, reason=None):
        return SimpleNamespace(windows=tuple(windows), unavailable_reason=reason)

    def test_session_and_week_windows_map_to_rolling_and_weekly_and_model_weeks_are_ignored(self):
        seen = []
        ad = crew_usage.HermesAccountAdapter(fetch=lambda p: seen.append(p) or self.snap(
            [window("Current session", 42.0), window("Current week", 71.5, hours=90),
             window("Opus week", 99.0, scope="model", hours=90)]))
        m = ad.read(config(adapter="hermes", provider="anthropic"))
        self.assertEqual(["anthropic"], seen)
        self.assertEqual((42.0, 71.5), (m["rolling"]["percent"], m["weekly"]["percent"]))
        self.assertAlmostEqual(NOW + 2 * HOUR, m["rolling"]["reset_epoch"])
        self.assertEqual("ok", m["weekly"]["status"])

    def test_no_provider_uses_the_coordinators_and_an_unavailable_snapshot_fails_open(self):
        seen = []
        ad = crew_usage.HermesAccountAdapter(fetch=lambda p: seen.append(p) or self.snap([window("Session", 100.0)]))
        from unittest import mock
        with mock.patch.object(crew_usage, "crew_provider", lambda: "openai-codex"):
            m = ad.read(config(adapter="hermes", provider=""))
        self.assertEqual(["openai-codex"], seen)
        self.assertEqual("rate-limited", m["rolling"]["status"])
        for snap in (None, self.snap([], reason="OAuth only"), self.snap([window("Opus week", 5.0, scope="model")])):
            with self.assertRaises(ValueError):
                crew_usage.HermesAccountAdapter(fetch=lambda p, s=snap: s).read(config(provider="x"))

    def test_the_monitor_turns_a_full_session_into_hold(self):
        crew_usage.ADAPTERS["hermes-test"] = crew_usage.HermesAccountAdapter(
            fetch=lambda p: self.snap([window("Current session", 93.0), window("Current week", 20.0)]))
        self.addCleanup(crew_usage.ADAPTERS.pop, "hermes-test", None)
        snap = crew_usage.UsageMonitor({"adapter": "hermes-test", "provider": "anthropic", "cache_seconds": 0},
                                       credential_loader=lambda *_: self.fail("key read")).snapshot()
        self.assertEqual(("HOLD", True), (snap["level"], snap["active"]))
        self.assertIn("rolling 93 >= hold 90", snap["reason"])


if __name__ == "__main__":
    unittest.main()
