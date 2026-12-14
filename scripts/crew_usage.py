#!/usr/bin/env python3
"""Provider-neutral usage meters and the reversible Crew dispatch governor.

The governor only holds cards that are still ready. Running workers finish on their own fallback chain. Every hold is
an ordinary kernel block whose newest lifecycle reason names the governor, so a restart needs no state file and an
owner's block is never mistaken for ours.
"""
import copy
import datetime
import json
import logging
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import crew_card  # noqa: E402
import crew_stop  # noqa: E402

USAGE_HOLD_MARK = crew_card.USAGE_HOLD_MARK
USAGE_WARN_MARK = crew_card.USAGE_WARN_MARK
GOVERNOR_NAME = "crew usage governor"
WINDOWS = ("rolling", "weekly")


def _plugin_version():
    try:
        with open(os.path.join(os.path.dirname(HERE), "plugin.yaml"), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("version:"):
                    return line.split(":", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


_PLUGIN_VERSION = _plugin_version()
USER_AGENT = "crew-usage/%s" % _PLUGIN_VERSION if _PLUGIN_VERSION else "crew-usage"

DEFAULT_SETTINGS = {
    "adapter": "",
    "provider": "",
    "credential": "",
    "endpoint": "",
    "cache_seconds": 60,
    "timeout_seconds": 5,
    "user_agent": USER_AGENT,
    "rolling_warn": 70,
    "rolling_hold": 90,
    "weekly_warn": 70,
    "weekly_hold": 90,
    "warn_priority": 0,
}
CONFIG_KEYS = {
    "adapter": "usage_adapter",
    "provider": "usage_provider",
    "credential": "usage_credential",
    "endpoint": "usage_endpoint",
    "cache_seconds": "usage_cache_seconds",
    "timeout_seconds": "usage_timeout_seconds",
    "user_agent": "usage_user_agent",
    "rolling_warn": "usage_rolling_warn",
    "rolling_hold": "usage_rolling_hold",
    "weekly_warn": "usage_weekly_warn",
    "weekly_hold": "usage_weekly_hold",
    "warn_priority": "usage_warn_priority",
}
NUMERIC_SETTINGS = {"cache_seconds", "timeout_seconds", "rolling_warn", "rolling_hold",
                    "weekly_warn", "weekly_hold", "warn_priority"}


def _number(value, fallback):
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def load_settings(overrides=None):
    """The effective, non-secret governor settings; the off switch is `crew.usage_governor: off`.

    Adapter, provider, credential and endpoint come from roles.json `usage_governor`, then the
    profile's `crew.usage_*` scalars, then explicit overrides. With no data at all the adapter
    stays empty and the meter is simply unavailable (fail open); no product name is a default.
    """
    out = dict(DEFAULT_SETTINGS)
    configured = False
    enabled = True
    declared = None
    try:
        declared = crew_card.roles_defaults().get("usage_governor")
    except Exception:  # noqa: BLE001 - a bad roles file must not stop dispatch
        declared = None
    if isinstance(declared, dict):
        configured = True
        for key in DEFAULT_SETTINGS:
            if key in declared:
                out[key] = declared[key]
        if "enabled" in declared:
            enabled = bool(declared["enabled"])
    for key, config_key in CONFIG_KEYS.items():
        try:
            value = crew_card.config_value(config_key)
        except Exception:  # noqa: BLE001
            value = None
        if value is not None:
            configured = True
            out[key] = value
    try:
        switch = crew_card.config_value("usage_governor")
    except Exception:  # noqa: BLE001
        switch = None
    if switch is not None:
        configured = True
        enabled = str(switch).strip().lower() not in ("off", "false", "0", "no", "disabled")
    if overrides:
        configured = True
        for key, value in overrides.items():
            if key == "usage_governor":
                enabled = str(value).strip().lower() not in ("off", "false", "0", "no", "disabled")
            elif key == "enabled":
                enabled = bool(value)
            elif key in DEFAULT_SETTINGS:
                out[key] = value
    for key in NUMERIC_SETTINGS:
        out[key] = _number(out[key], DEFAULT_SETTINGS[key])
    out["cache_seconds"] = max(0.0, out["cache_seconds"])
    out["timeout_seconds"] = max(0.1, out["timeout_seconds"])
    out["enabled"] = enabled
    out["configured"] = configured
    return out


def pool_credential(provider, credential_id):
    """The selected pool row's runtime key, or "". No part of the key is logged or returned in an error."""
    root = crew_card.hermes_root()
    if root not in sys.path and os.path.isdir(root):
        sys.path.append(root)
    from agent.credential_pool import load_pool
    pool = load_pool(provider)
    entries = pool.entries()
    entry = next((item for item in entries if credential_id and item.id == credential_id), None)
    if entry is None and not credential_id:
        entry = pool.select()
    elif entry is None and len(entries) == 1:
        # Older pools generated a random row id. A sole credential is unambiguous; multiple rows still require the
        # configured id so the governor never reads a different account's meter by accident.
        entry = entries[0]
    return str(entry.runtime_api_key if entry is not None else "").strip()


def _reset_epoch(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError("reset is not text")
    parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


class GoUsageAdapter:
    """Translate the OpenCode Go usage document into the monitor's provider-neutral meter shape."""

    def fetch(self, endpoint, key, timeout, opener, user_agent=None):
        request = urllib.request.Request(endpoint, headers={"Authorization": "Bearer " + key,
                                                            "Accept": "application/json",
                                                            "User-Agent": user_agent or USER_AGENT})
        with opener(request, timeout=timeout) as response:
            payload = json.load(response)
        return self.parse(payload)

    def parse(self, payload):
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if not isinstance(usage, dict):
            raise ValueError("usage object missing")
        out = {}
        for name in WINDOWS + ("monthly",):
            raw = usage.get(name)
            if name == "monthly" and raw is None:
                continue
            if not isinstance(raw, dict) or raw.get("status") not in ("ok", "rate-limited"):
                raise ValueError("meter invalid")
            percent = raw.get("percent")
            if isinstance(percent, bool) or not isinstance(percent, (int, float)):
                raise ValueError("percent invalid")
            reset = raw.get("resetsAt")
            out[name] = {"status": raw["status"], "percent": float(percent), "resets_at": reset or "",
                         "reset_epoch": _reset_epoch(reset)}
        return out


ADAPTERS = {"opencode-go": GoUsageAdapter()}


def evaluate(meters, settings):
    """Overall OK/WARN/HOLD, per-meter levels, and the earliest reset among meters causing that level."""
    ranked = {}
    offenders = {level: [] for level in ("WARN", "HOLD")}
    for name in WINDOWS:
        meter = meters[name]
        percent = meter["percent"]
        if meter["status"] == "rate-limited" or percent >= settings[name + "_hold"]:
            level = "HOLD"
            why = "%s %s (rate-limited)" % (name, _percent(percent)) if meter["status"] == "rate-limited" \
                else "%s %s >= hold %s" % (name, _percent(percent), _percent(settings[name + "_hold"]))
            offenders["HOLD"].append((meter, why))
        elif percent >= settings[name + "_warn"]:
            level = "WARN"
            offenders["WARN"].append((meter, "%s %s >= warn %s" % (
                name, _percent(percent), _percent(settings[name + "_warn"]))))
        else:
            level = "OK"
        ranked[name] = dict(meter, level=level)
    if "monthly" in meters:
        ranked["monthly"] = dict(meters["monthly"], level="INFO")
    level = "HOLD" if offenders["HOLD"] else ("WARN" if offenders["WARN"] else "OK")
    causing = offenders[level] if level != "OK" else []
    resets = [(meter["reset_epoch"], meter["resets_at"]) for meter, _why in causing
              if meter.get("reset_epoch") is not None]
    reset_epoch, resets_at = min(resets) if resets else (None, "")
    return {"level": level, "meters": ranked, "reason": "; ".join(why for _meter, why in causing),
            "reset_epoch": reset_epoch, "resets_at": resets_at}


def _percent(value):
    value = float(value)
    return str(int(value)) if value.is_integer() else ("%.1f" % value).rstrip("0").rstrip(".")


def _short_reset(epoch):
    if epoch is None:
        return ""
    return datetime.datetime.fromtimestamp(epoch).astimezone().strftime("%H:%M")


class UsageMonitor:
    """Sixty-second cached meter reads. Every failure is sanitized, cached, and fails open."""

    def __init__(self, settings=None, credential_loader=None, opener=None, monotonic=None):
        self.overrides = settings
        self.credential_loader = credential_loader or pool_credential
        self.opener = opener or urllib.request.urlopen
        self.monotonic = monotonic or time.monotonic
        self._cache = None
        self._cache_at = 0.0
        self._cache_key = None
        self._notice_key = None

    def config(self):
        return load_settings(self.overrides)

    def _result(self, config, **fields):
        out = {"enabled": config["enabled"], "active": False, "configured": config["configured"],
               "level": "OK", "meters": {}, "reason": "", "reset_epoch": None, "resets_at": "", "note": "",
               "notice": ""}
        out.update(fields)
        key = (out["active"], out["level"], out["reason"], out["resets_at"], out["note"])
        if key != self._notice_key and (out["note"] or out["level"] != "OK"):
            out["notice"] = out["note"] or out["reason"]
        self._notice_key = key
        return out

    def snapshot(self):
        config = self.config()
        cache_key = tuple(sorted((key, value) for key, value in config.items()))
        if not config["enabled"]:
            return self._result(config, note="usage governor off")
        tick = self.monotonic()
        if self._cache is not None and cache_key == self._cache_key \
                and tick - self._cache_at < config["cache_seconds"]:
            cached = copy.deepcopy(self._cache)
            cached["notice"] = ""
            return cached
        adapter = ADAPTERS.get(str(config["adapter"]))
        if adapter is None:
            out = self._result(config, note="usage meter unavailable: no adapter for %s; fail open" % config["adapter"])
        else:
            try:
                key = self.credential_loader(str(config["provider"]), str(config["credential"] or ""))
            except Exception:  # noqa: BLE001 - credential backends are outside the plugin
                key = ""
                credential_error = True
            else:
                credential_error = False
            if credential_error:
                out = self._result(config, note="usage credential read failed; fail open")
            elif not key:
                out = self._result(config, note="no usage credential for %s; governor inactive" % config["provider"])
            else:
                try:
                    meters = adapter.fetch(str(config["endpoint"]), key, float(config["timeout_seconds"]), self.opener,
                                           str(config.get("user_agent") or USER_AGENT))
                    out = self._result(config, active=True, **evaluate(meters, config))
                except urllib.error.HTTPError as exc:
                    out = self._result(config, note="usage meter unavailable (HTTP %s); fail open" % exc.code)
                except (socket.timeout, TimeoutError):
                    out = self._result(config, note="usage meter timeout; fail open")
                except urllib.error.URLError as exc:
                    if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
                        out = self._result(config, note="usage meter timeout; fail open")
                    else:
                        out = self._result(config, note="usage meter network error; fail open")
                except Exception:  # noqa: BLE001 - malformed payloads and adapter errors never throttle or crash
                    out = self._result(config, note="usage meter unreadable; fail open")
                finally:
                    key = ""
        self._cache = copy.deepcopy(out)
        self._cache_at = tick
        self._cache_key = cache_key
        return out


def unavailable_line(snapshot):
    if snapshot.get("active") or not snapshot.get("enabled") or not snapshot.get("configured"):
        return ""
    reason = snapshot.get("note") or "unavailable"
    reason = reason.replace("; governor inactive", "").replace("; fail open", "").strip()
    return "usage meter unavailable (%s), governor not holding anything" % reason


def format_usage(snapshot):
    """One safe line for /crew-status, /crew-usage and the CLI; no request or credential data is present."""
    if not snapshot["enabled"]:
        return "usage: governor off"
    if snapshot["active"]:
        parts = []
        for name in WINDOWS + ("monthly",):
            meter = snapshot["meters"].get(name)
            if not meter:
                continue
            word = "%s %s%%" % (name, _percent(meter["percent"]))
            if name in WINDOWS and meter.get("reset_epoch") is not None:
                word += " (resets %s)" % _short_reset(meter["reset_epoch"])
            parts.append(word)
        return "usage: %s, level %s" % (", ".join(parts), snapshot["level"])
    note = snapshot["note"] or "usage meter unavailable; fail open"
    if note.startswith("no usage credential"):
        return "usage: inactive (%s), level OK" % note.replace("; governor inactive", "")
    if note == "usage governor off":
        return "usage: governor off"
    return "usage: unavailable (%s), level OK" % note


def report(snapshot):
    unavailable = unavailable_line(snapshot)
    lines = [unavailable] if unavailable else [format_usage(snapshot)]
    if snapshot.get("reason"):
        lines.append("reason: " + snapshot["reason"])
    if snapshot.get("resets_at"):
        lines.append("earliest clearing reset: " + snapshot["resets_at"])
    if snapshot.get("note") and snapshot["active"]:
        lines.append("note: " + snapshot["note"])
    return "\n".join(lines)


def _board_db(board):
    try:
        return crew_card.kanban_db(board) if board else crew_card.kanban_db()
    except Exception:  # noqa: BLE001
        return None


def pool_parks(level, pool):
    """Whether a usage level parks a card whose effective model sits in allowance `pool`.

    A card on a known free pool runs on an exhausted paid allowance, so it is never parked. A card
    on a known paid pool is parked at WARN and HOLD. An unknown pool is fail-safe: parked only at
    HOLD, never at WARN."""
    if pool == "free":
        return False
    if pool:
        return level in ("WARN", "HOLD")
    return level == "HOLD"


def _ready_cards(db):
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        try:
            return [{"id": row[0], "priority": row[1] or 0, "assignee": row[2] or "",
                     "model": row[3] or "", "provider": row[4] or ""} for row in conn.execute(
                "select id, priority, assignee, model_override, provider_override from tasks "
                "where status = 'ready' order by priority desc, created_at")]
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return []


def _comment(board, card_id, text):
    try:
        return crew_card._kanban(["comment", card_id, text], board=board).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _reason(mark, snapshot):
    until = snapshot.get("resets_at") or "meter clears"
    detail = snapshot.get("reason") or "meter cleared"
    return "%s%s - %s" % (mark, until, detail)


def _card_status(db, card_id):
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        try:
            row = conn.execute("select status from tasks where id = ?", (card_id,)).fetchone()
            return row[0] if row else "?"
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return "?"


def _metered_by(card, provider):
    """Does the governor's meter (one provider's allowance) cover this card? Its effective provider is its own
    pin, else the assignee profile's. A card on another provider is never parked by this meter: one provider's
    exhausted allowance says nothing about another's. An unknown provider stays covered (fail safe)."""
    if not provider:
        return True
    eff = card.get("provider") or (crew_card.profile_model(card["assignee"])[0] if card.get("assignee") else None)
    return not eff or str(eff).strip().lower() == str(provider).strip().lower()


def park_ready(db, board, snapshot, mark, warn_priority=None, provider=None):
    actions = []
    for card in _ready_cards(db):
        if warn_priority is not None and card["priority"] > warn_priority:
            continue
        if not _metered_by(card, provider):
            continue
        pool = crew_card.card_pool(card["assignee"], card["provider"], card["model"])
        if not pool_parks(snapshot.get("level", ""), pool):
            continue
        reason = _reason(mark, snapshot)
        if _card_status(db, card["id"]) != "ready":
            continue
        with crew_stop.on_db(db):
            word, _output = crew_stop.park_card(card["id"], False, reason=reason)
        ok = word in ("block", "already parked")
        text = "%s: %s; %s; reset %s" % (GOVERNOR_NAME, snapshot["level"], snapshot["reason"],
                                        snapshot.get("resets_at") or "not supplied")
        commented = _comment(board, card["id"], text) if ok and word != "already parked" else False
        actions.append({"action": "parked" if ok else "park-failed", "card": card["id"], "reason": reason,
                        "commented": commented})
    return actions


def release_owned(db, board, snapshot, why, high_priority_only=False, warn_priority=0):
    """Unblock only cards whose NEWEST lifecycle reason is a governor mark; later owner blocks win."""
    actions = []
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        try:
            cards = [{"id": row[0], "priority": row[1] or 0} for row in conn.execute(
                "select id, priority from tasks where status in ('blocked', 'scheduled')")]
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return []
    for card in cards:
        owned = crew_card.parked_by_usage(db, card["id"])
        if not owned or (high_priority_only and card["priority"] <= warn_priority):
            continue
        with crew_card.on_board(board):
            result = crew_card.lift_block(card["id"])
        if result["rc"] != 0:
            actions.append({"action": "release-failed", "card": card["id"], "reason": owned["reason"]})
            continue
        detail = snapshot.get("reason") or why
        text = "%s: released %s (%s); rolling/weekly meter %s; reset %s" % (
            GOVERNOR_NAME, owned["mark"].strip(), why, detail or "unavailable",
            snapshot.get("resets_at") or "not supplied")
        commented = _comment(board, card["id"], text)
        actions.append({"action": "released", "card": card["id"], "reason": owned["reason"],
                        "commented": commented})
    return actions


def govern(board=None, monitor=None, now=None):
    """Apply the meter to future dispatch only. No running card is killed, edited, blocked or released."""
    monitor = monitor or UsageMonitor()
    snapshot = monitor.snapshot()
    db = _board_db(board)
    if not db:
        return {"snapshot": snapshot, "actions": []}
    config = monitor.config()
    now = time.time() if now is None else now
    expired = snapshot.get("reset_epoch") is not None and now >= snapshot["reset_epoch"]
    if not config["enabled"]:
        actions = release_owned(db, board, snapshot, "governor off")
    elif not snapshot["active"]:
        actions = release_owned(db, board, snapshot, "meter unavailable; fail open")
    elif snapshot["level"] == "OK" or expired:
        actions = release_owned(db, board, snapshot, "reset passed" if expired else "meter cleared")
    elif snapshot["level"] == "WARN":
        actions = release_owned(db, board, snapshot, "HOLD cleared", high_priority_only=True,
                                warn_priority=config["warn_priority"])
        actions += park_ready(db, board, snapshot, USAGE_WARN_MARK, warn_priority=config["warn_priority"],
                              provider=config.get("provider"))
    else:
        actions = park_ready(db, board, snapshot, USAGE_HOLD_MARK, provider=config.get("provider"))
    return {"snapshot": snapshot, "actions": actions}


_MONITOR = None


def shared_monitor():
    global _MONITOR
    if _MONITOR is None:
        _MONITOR = UsageMonitor()
    return _MONITOR


def status_line():
    """A status suffix only when the governor is configured in settings.

    Unconfigured installs keep their old status output byte-for-byte and never touch the network or the credential
    pool here; /crew-usage and crew_card.py usage still read the meter on demand, and the dispatch tick still
    governs whenever an adapter and a key are found.
    """
    monitor = shared_monitor()
    if not monitor.config()["configured"]:
        return ""
    snap = monitor.snapshot()
    unavailable = unavailable_line(snap)
    return unavailable or format_usage(snap)


def command_text():
    return report(shared_monitor().snapshot())


def tick(board=None, dry_run=False, outcome=None, **_kw):
    """Dispatch observer: apply the governor and log one sanitized note per meter/action transition."""
    if dry_run or outcome == "skipped_locked":
        return None
    try:
        result = govern(board=board, monitor=shared_monitor())
        snapshot = result["snapshot"]
        if snapshot.get("notice"):
            logging.getLogger(__name__).warning("crew %s", format_usage(snapshot))
        for action in result["actions"]:
            logging.getLogger(__name__).info("crew usage governor: %s %s", action["action"], action["card"])
    except Exception:  # noqa: BLE001 - a dispatcher observer must never break dispatch
        pass
    return None
