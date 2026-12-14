#!/usr/bin/env python3
"""Crew card tool: open contract cards on the kanban board and record verifier verdicts.

Deterministic, stdlib only. Used by the plugin's kanban_create hooks, by the coordinator loop and by the
crew-verifier profile. The contract gate lives here, not only in a prompt: a card is refused
unless it carries a goal, the artifact, where it lands, who it is for, "Done when:", a proof
command the verifier can run and a token budget.

  crew_card.py open   --title T --goal G --role <writer role> --artifact A --lands L
                      --audience W --done-when D --proof-cmd C [--budget N] [--constraints X]
                      [--parent ID ...] [--max-runtime 60m] [--dry-run] [--json]
  crew_card.py plan   --spec plan.json [--dry-run] [--json]
      parent contract card + independent child cards (one writer each, distinct artifacts)
      + a coordinator close-out card that waits for every child.
  crew_card.py verdict --card ID [--command '<extra check>'] [--timeout 300]
      runs the card's proof command itself, stores the raw output with the verdict under
      $HERMES_HOME/crew/verdicts/<card>.jsonl; exit 0 PASS, 1 FAIL, 3 second FAIL (handed back: request-changes or a transient block).
  crew_card.py retry --card ID [--budget N] [--dry-run]   raise the ceiling, unblock, run again
  crew_card.py show-contract --card ID
      prints only the contract fields of a card (what the verifier may read).
"""
import argparse
import contextlib
import difflib
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

HERE_SCRIPTS = os.path.dirname(os.path.abspath(__file__))
if HERE_SCRIPTS not in sys.path:
    sys.path.insert(0, HERE_SCRIPTS)
import crew_safety  # noqa: E402 - the one runner of a proof command, and the mode it runs in

# Roles are data (roles.json `kind`): exactly one coordinator and one verifier, the core every crew has, plus
# the writer roles of the installed lineup. DEFAULT_WRITERS is the shipped crew, used when roles.json says nothing.
CORE_ROLES = ("coordinator", "verifier")
DEFAULT_WRITERS = ("worker", "content")
WRITER_ROLES = DEFAULT_WRITERS   # kept for old importers; read writer_roles() instead
DEFAULT_PREFIX = "crew-"
DEFAULT_BUDGET = 1000000
BUDGET_FLOOR = 120000   # used when roles.json carries no budget_floor_tokens
MAX_CONSECUTIVE_FAILURES = 5   # used when roles.json carries no max_consecutive_failures
MAX_WINDOW_FAILURES = 8        # used when roles.json carries no max_window_failures
FAILURE_WINDOW_CALLS = 25      # used when roles.json carries no failure_window_calls
DEFAULT_RUNTIME = "60m"
OUTPUT_KEEP = 4000
OUTPUT_TAIL_KEEP = 2000
# Proof commands that name this script run in bash on every OS (Git Bash on Windows), where a backslash is an escape:
# the path is written with forward slashes, which Windows accepts everywhere.
SELF = os.path.abspath(__file__).replace(os.sep, "/") if os.name == "nt" else os.path.abspath(__file__)


IS_WINDOWS = os.name == "nt"     # a name of its own so a test can pin the Windows layout on Linux
# How a bash command line (a proof, a worker's instruction) names the interpreter that runs crew's scripts. Windows
# has no `python3`: it is the interpreter running this script, quoted, with forward slashes (Git Bash reads those).
PYTHON = '"%s"' % sys.executable.replace("\\", "/") if IS_WINDOWS else "python3"


def default_home():
    """Hermes's platform default home when HERMES_HOME is unset (hermes_constants._get_platform_default_hermes_home):
    %LOCALAPPDATA%\\hermes on native Windows, ~/.hermes everywhere else. The one place crew names that default."""
    if IS_WINDOWS:
        local = (os.environ.get("LOCALAPPDATA") or "").strip()
        return os.path.join(local or os.path.join(os.path.expanduser("~"), "AppData", "Local"), "hermes")
    return os.path.expanduser("~/.hermes")


def hermes_home():
    return os.environ.get("HERMES_HOME") or default_home()


def base_home():
    h = os.path.abspath(hermes_home())
    if os.path.basename(os.path.dirname(h)) == "profiles":
        return os.path.dirname(os.path.dirname(h))
    return h


def current_profile():
    h = os.path.abspath(hermes_home())
    if os.path.basename(os.path.dirname(h)) == "profiles":
        return os.path.basename(h)
    return "default"


def owner_profile():
    """The profile crew was installed into: the owner's own chat profile, where cards are opened from and
    reported back to. CREW_OWNER_PROFILE wins; else the name install.py recorded in
    <base home>/crew/owner.json; else "default" (the base home itself)."""
    env = (os.environ.get("CREW_OWNER_PROFILE") or "").strip()
    if env:
        return env
    try:
        with open(os.path.join(base_home(), "crew", "owner.json"), encoding="utf-8") as fh:
            name = str(json.load(fh).get("profile") or "").strip()
        if name:
            return name
    except (OSError, ValueError, AttributeError):
        pass
    return "default"


def profile_home(name):
    """A profile's home: <base home>/profiles/<name>, or the base home itself for "default"."""
    name = (name or "").strip()
    if not name or name == "default":
        return base_home()
    return os.path.join(base_home(), "profiles", name)


def owner_home():
    return profile_home(owner_profile())


def package_dir():
    """The crew package checkout (the one install.py ran from): CREW_PKG, else the checkout this script sits in,
    else the path install.py recorded in <base home>/crew/owner.json. None when none of them is a checkout."""
    here = os.path.dirname(HERE_SCRIPTS)
    cands = [os.environ.get("CREW_PKG") or "", here]
    try:
        with open(os.path.join(base_home(), "crew", "owner.json"), encoding="utf-8") as fh:
            cands.append(str(json.load(fh).get("package") or ""))
    except (OSError, ValueError, AttributeError):
        pass
    for c in cands:
        if c and os.path.isfile(os.path.join(c, "install.py")) and os.path.isfile(os.path.join(c, "plugin.yaml")):
            return c
    return None


def dashboard_url():
    """Where the crew board is reached, for links: CREW_DASHBOARD_URL, else the public URL install.py --publish
    recorded in <base home>/crew/owner.json, else the local http service."""
    env = (os.environ.get("CREW_DASHBOARD_URL") or "").strip()
    if env:
        return env.rstrip("/")
    try:
        with open(os.path.join(base_home(), "crew", "owner.json"), encoding="utf-8") as fh:
            url = str(json.load(fh).get("dashboard_url") or "").strip()
        if url:
            return url.rstrip("/")
    except (OSError, ValueError, AttributeError):
        pass
    return "http://127.0.0.1:%s" % (os.environ.get("CREW_GRAPH_PORT") or "8799")


def card_url(card_id, base=None):
    """The one link to a card that every surface opens: <dashboard>/crew?card=<id>. The standalone page, the Hermes
    web tab (mounted at /crew) and Desktop's Crew page all read ?card=; /card/<id> still opens on the standalone page."""
    base = (base if base is not None else dashboard_url()).strip().rstrip("/")
    if base.endswith("/crew"):
        base = base[:-len("/crew")]
    return "%s/crew?card=%s" % (base, urllib.parse.quote(str(card_id), safe=""))


GATEWAY_HEARTBEAT_STALE_S = 120   # hermes gateway/status.py _RUNTIME_STATUS_STALE_TTL_S: 2x its 60 s housekeeping beat
GATEWAY_START_HINT = "hermes gateway run (or hermes gateway install to start it automatically)"


def dispatcher_state(home=None):
    """Is the kanban dispatcher (it runs inside the Hermes gateway) alive? {"alive": bool, "detail": str, "command": str}.

    Two plain file reads and one pid probe, no subprocess and no Hermes import (crew also runs under a bare
    interpreter): <home>/gateway.pid names the process (JSON {"pid": ...} or a bare pid; gateway/status.py
    _read_pid_record), and <home>/gateway_state.json carries the housekeeping heartbeat `updated_at` the gateway
    re-stamps every 60 s (gateway/status.py runtime_status_heartbeat_age_s). A live pid whose heartbeat is older
    than 120 s is a wedged loop: housekeeping, cron and the kanban dispatcher freeze together (hermes_cli/gateway.py
    _runtime_health_lines). A live pid with no state file reads alive: the pid is all there is to go on."""
    home = home or base_home()
    import crew_proc
    pid = 0
    try:
        with open(os.path.join(home, "gateway.pid"), encoding="utf-8") as fh:
            raw = fh.read().strip()
        try:
            rec = json.loads(raw)
            pid = int(rec["pid"] if isinstance(rec, dict) else rec)
        except (ValueError, KeyError, TypeError):
            pid = 0
    except OSError:
        pid = 0
    if pid <= 0:
        return {"alive": False, "detail": "the gateway is not running (no gateway.pid in %s)" % home,
                "command": GATEWAY_START_HINT}
    if not crew_proc.alive(pid):
        return {"alive": False, "detail": "the gateway is not running (pid %d in gateway.pid is gone)" % pid,
                "command": GATEWAY_START_HINT}
    age = None
    try:
        from datetime import datetime, timezone
        with open(os.path.join(home, "gateway_state.json"), encoding="utf-8") as fh:
            stamp = str(json.load(fh).get("updated_at") or "")
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        age = max(0, int((datetime.now(timezone.utc) - when).total_seconds()))
    except (OSError, ValueError, AttributeError, TypeError):
        age = None
    if age is not None and age > GATEWAY_HEARTBEAT_STALE_S:
        return {"alive": False,
                "detail": "the gateway (pid %d) has not ticked for %d s, so it looks frozen" % (pid, age),
                "command": "hermes gateway restart"}
    return {"alive": True, "detail": "the gateway is running (pid %d)" % pid, "command": ""}


def dispatcher_warning(home=None):
    """One plain sentence for the owner when the dispatcher is down, "" when it is alive."""
    st = dispatcher_state(home)
    if st["alive"]:
        return ""
    return "%s: a card does not start until it runs. Start it with %s." % (
        st["detail"][0].upper() + st["detail"][1:], st["command"])


def hermes_bin():
    if IS_WINDOWS:      # the Windows installer's launcher dir; PATH may not carry it in a service or scheduled task
        fallback = os.path.join(default_home(), "bin", "hermes.exe")
    else:
        fallback = os.path.expanduser("~/.local/bin/hermes")
    found = os.environ.get("HERMES_BIN") or shutil.which("hermes")
    if IS_WINDOWS and not os.environ.get("HERMES_BIN") and (not found or is_batch_launcher(found)):
        found = hermes_exe() or found
    return found or fallback


def is_batch_launcher(path):
    """True for a .cmd/.bat launcher. cmd.exe ends an argument at its first newline, so a multi-line card body
    passed through one arrives as its first line (measured 2026-10-14: Hermes Desktop's bin\\hermes.cmd)."""
    return os.path.splitext(path or "")[1].lower() in (".cmd", ".bat")


def hermes_exe():
    """A real hermes.exe on Windows ("" when there is none): the Hermes checkout's own launcher, the installer's bin, then
    the venv beside Hermes's python. A venv under <home>\\installs\\<hash>\\ is a package-manager environment bound to a
    build snapshot, with an install_id of its own: crew never adopts its hermes.exe."""
    py = hermes_python()
    candidates = [os.path.join(hermes_root(), ".hermes", "bin", "hermes.exe"), os.path.join(default_home(), "bin", "hermes.exe")]
    if py and os.sep + "installs" + os.sep not in os.path.normpath(py).lower():
        candidates.append(os.path.join(os.path.dirname(py), "hermes.exe"))
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return ""


def config_value(key, section="crew", home=None):
    """Read one scalar of a top-level section of a profile's config.yaml (this profile's `crew:` by default)
    without a YAML dependency."""
    path = os.path.join(home or hermes_home(), "config.yaml")
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    inside = False
    for line in lines:
        if re.match(r"^%s:\s*$" % re.escape(section), line):
            inside = True
            continue
        if inside:
            if line and not line.startswith(" "):
                break
            m = re.match(r"^\s+%s:\s*(.+?)\s*$" % re.escape(key), line)
            if m:
                return m.group(1).strip("'\"")
    return None


def profile_prefix():
    return os.environ.get("CREW_PROFILE_PREFIX") or config_value("profile_prefix") or DEFAULT_PREFIX


def profile_exists(name):
    if name == "default":
        return True
    return os.path.isfile(os.path.join(base_home(), "profiles", name, "config.yaml"))


def role_profile(role):
    """Assignee for a role: <prefix><role> when that profile exists, else the current profile."""
    name = profile_prefix() + role
    return name if profile_exists(name) else current_profile()


def allowance_pools():
    """The `allowance_pool` data of roles.json: {provider: {pool: [models], "_default": pool}}.

    Models sharing one allowance are one pool; a provider with no entry here has no pool mapping and
    every model of it is simply unknown to the pool logic (the old behaviour everywhere)."""
    pools = roles_defaults().get("allowance_pool")
    return pools if isinstance(pools, dict) else {}


def allowance_pool(provider, model):
    """The allowance pool of one provider/model pair, or None when no mapping covers it.

    A model listed under a pool wins; an unlisted model of a mapped provider falls to that provider's
    `_default` pool (the shipped data lists only the free models and defaults the rest to
    the one paid pool). A leading "<provider>/" on the model id is dropped, and supplies the
    provider when the provider field is empty."""
    prov = str(provider or "").strip()
    mod = str(model or "").strip()
    if not mod:
        return None
    if not prov and "/" in mod:
        prov = mod.split("/", 1)[0].strip()
    if not prov:
        return None
    pools = allowance_pools()
    mapping = pools.get(prov) or pools.get(prov.lower())
    if not isinstance(mapping, dict):
        return None
    if mod.lower().startswith((prov + "/").lower()):
        mod = mod[len(prov) + 1:]
    for pool, models in mapping.items():
        if pool == "_default" or not isinstance(models, list):
            continue
        if any(mod.lower() == str(m).strip().lower() for m in models):
            return pool
    default = mapping.get("_default")
    return default if isinstance(default, str) and default.strip() else None


def failure_policy():
    """The `failure_policy` data of roles.json, with `crew.failure_policy.*` settings replacing single keys.

    blocked/dead-model/auth word lists, the escalation repeat count, the wall words and the per-kind
    heal actions live here as data so the shipped values are the behaviour until an owner edits them.
    A settings scalar replaces one key: a comma list for a word list, an integer for the repeats, and
    `crew.failure_policy.actions.<kind>` for one action."""
    declared = roles_defaults().get("failure_policy")
    out = dict(declared) if isinstance(declared, dict) else {}
    for key in ("blocker_words", "dead_model_words", "auth_words"):
        try:
            value = config_value("failure_policy." + key)
        except Exception:  # noqa: BLE001 - a bad settings file must not stop the heal
            value = None
        if value is not None:
            out[key] = [word.strip() for word in str(value).split(",") if word.strip()]
    try:
        value = config_value("failure_policy.escalation_repeats")
    except Exception:  # noqa: BLE001
        value = None
    if value is not None:
        try:
            out["escalation_repeats"] = int(str(value).strip())
        except ValueError:
            pass
    actions = dict(out.get("actions") or {}) if isinstance(out.get("actions"), dict) else {}
    for kind in ("timeout", "tool_error", "spawn_failed"):
        try:
            value = config_value("failure_policy.actions." + kind)
        except Exception:  # noqa: BLE001
            value = None
        if value:
            actions[kind] = str(value).strip()
    if actions:
        out["actions"] = actions
    return out


def fallback_blocklist(role=None):
    """The `fallback_blocklist` data of roles.json: [(provider, model, why)] that must not be used as a
    fallback for one role (every role's list when `role` is None).

    Entries are {"provider", "model", "why"} dicts, or "provider/model" / bare model strings."""
    declared = roles_defaults().get("fallback_blocklist")
    if not isinstance(declared, dict):
        return [] if role else {}

    def entries(raw):
        out = []
        for item in raw or []:
            if isinstance(item, dict) and str(item.get("model") or "").strip():
                out.append((str(item.get("provider") or "").strip(),
                            str(item["model"]).strip(), str(item.get("why") or "").strip()))
            elif isinstance(item, str) and item.strip():
                prov, _, model = item.strip().partition("/")
                out.append((prov.strip(), (model or prov).strip(), ""))
        return out

    if role:
        return entries(declared.get(str(role).strip().lower()))
    return {str(name).strip().lower(): entries(raw) for name, raw in declared.items()}


def is_fallback_blocked(role, provider, model):
    """True when provider/model is on this role's fallback blocklist (a bare model blocks any provider)."""
    mod = str(model or "").strip().lower()
    prov = str(provider or "").strip().lower()
    if not mod:
        return False
    for blocked_prov, blocked_model, _why in fallback_blocklist(role):
        if blocked_model.lower() == mod and (not blocked_prov or not prov
                                             or blocked_prov.lower() == prov):
            return True
    return False


def sanitize_text(text, limit=300):
    """One line of text with credential-shaped values redacted (the quota log's redaction, shared)."""
    value = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", str(text or ""))
    value = re.sub(r"(?i)(authorization|api[_-]?key|access[_-]?token|token|secret|password)\s*[:=]\s*\S+",
                   r"\1=[redacted]", value)
    value = re.sub(r"(?i)\b(?:sk|oc|ghp|gho|xox[bpars])[-_][A-Za-z0-9_-]{8,}\b", "[redacted]", value)
    value = re.sub(r"[A-Za-z0-9_-]{40,}", "[redacted]", value)
    return " ".join(value.split())[:limit]


def known_model_classes():
    """Every model class named in the shipped data (role entries' model_class plus the ceiling's names)."""
    names = {str(r.get("model_class") or "").strip().lower() for r in role_entries()}
    ceiling = roles_defaults().get("model_ceiling")
    if isinstance(ceiling, dict):
        names |= {str(v).strip().lower() for v in ceiling.values() if str(v or "").strip()}
    return sorted(n for n in names if n)


def model_class_rank(name):
    """A model class's rank among the classes the data names (alphabetical: cheap below strong), or None."""
    classes = known_model_classes()
    name = str(name or "").strip().lower()
    return classes.index(name) if name in classes else None


def model_ceiling():
    """The `model_ceiling` data of roles.json: {role or task class: max model class}. Empty = no ceiling."""
    declared = roles_defaults().get("model_ceiling")
    if not isinstance(declared, dict):
        return {}
    return {str(k).strip().lower(): str(v).strip().lower()
            for k, v in declared.items() if str(k or "").strip() and str(v or "").strip()}


def ceiling_for(role="", task_class=""):
    """(key, max class) the ceiling under `role` or `task_class` names, else (None, None)."""
    ceiling = model_ceiling()
    for key in (str(role or "").strip().lower(), str(task_class or "").strip().lower()):
        if key and ceiling.get(key):
            return key, ceiling[key]
    if ceiling.get("default"):
        return "default", ceiling["default"]
    return None, None


def model_class_of(provider, model, role=""):
    """The model class of a pin: its allowance pool decides (a non-free pool is the strong class, the
    free pool the cheap one); an unmapped model takes its role's class."""
    pool = allowance_pool(provider, model)
    classes = known_model_classes()
    if pool == "free" and "cheap" in classes:
        return "cheap"
    if pool and pool != "free" and "strong" in classes:
        return "strong"
    return str(role_entry(role).get("model_class") or "").strip().lower()


def pin_ceiling_refusal(role="", task_class="", model_class="", allow_reason=""):
    """'' when a pin of `model_class` may stand for this role/task class, else the refusal naming the ceiling.

    No ceiling data, an unknown class on either side, or a recorded `--allow-expensive` reason lets the
    pin stand (the caller records the reason as a card event)."""
    if str(allow_reason or "").strip():
        return ""
    key, ceiling = ceiling_for(role, task_class)
    if not key:
        return ""
    rank, cap = model_class_rank(model_class), model_class_rank(ceiling)
    if rank is None or cap is None or rank <= cap:
        return ""
    return ("pin refused: model class %s is above the %s ceiling %s (roles.json model_ceiling); "
            "pass --allow-expensive \"<reason>\" to pin anyway" % (model_class, key, ceiling))


def profile_model(profile=None):
    """(provider, model) the profile itself runs, read from its config.yaml `model:` block only.

    (None, None) when the file or the block is unreadable. No credential section is ever read.
    Today's config.yaml from the Hermes writer nests the values as flow mappings
    (`model: {default: ..., provider: ...}`), and a quoted scalar may carry a trailing comment; both
    forms are read, with the comment split only outside quotes."""
    path = os.path.join(profile_home(profile or current_profile()), "config.yaml")
    prov = model = None
    block = False
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return None, None

    def scalar(v):
        v = v.strip()
        if v[:1] in ("'", '"'):
            quote = v[0]
            end = v.find(quote, 1)
            v = v[1:end] if end > 0 else v[1:]
        elif "#" in v:
            v = v.split("#", 1)[0].strip()
        return v.strip().strip("'\"")

    with fh:
        for line in fh:
            if line.startswith("model:"):
                rest = line[len("model:"):].strip()
                if rest.startswith("{"):
                    end = rest.find("}")
                    if end > 0:
                        rest = rest[:end + 1]
                    for part in rest.strip("{}").split(","):
                        k, _, v = part.partition(":")
                        if k.strip() == "provider":
                            prov = scalar(v) or None
                        elif k.strip() == "default":
                            model = scalar(v) or None
                    return prov, model
                block = True
                continue
            if block:
                if not line.strip():
                    continue
                if line[:1] not in (" ", "\t"):
                    break
                k, _, v = line.strip().partition(":")
                if k == "provider":
                    prov = scalar(v) or None
                elif k == "default":
                    model = scalar(v) or None
    return prov, model


def card_pool(assignee, provider, model):
    """The allowance pool a card's effective model runs in: its own pin when it carries one, else the
    assignee profile's default model. None when no pool mapping covers the effective model."""
    pool = allowance_pool(provider, model)
    if pool is None and model and not provider and assignee:
        pool = allowance_pool(profile_model(assignee)[0], model)
    if pool is None and not model and assignee:
        prov, mod = profile_model(assignee)
        pool = allowance_pool(prov, mod)
    return pool


_ROLES_MERGE_KEYS = ("allowance_pool", "failure_policy", "usage_governor",
                     "fallback_blocklist", "model_ceiling", "model_catalog_url")


def _load_roles_file(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def roles_defaults():
    shipped_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "roles", "roles.json")
    merged = _load_roles_file(shipped_path)
    profile = _load_roles_file(os.path.join(hermes_home(), "roles", "crew", "roles.json"))
    if merged is None:
        return profile or {}
    if profile is None:
        return merged
    out = dict(merged)
    for key, value in profile.items():
        shipped_value = merged.get(key)
        if (key in _ROLES_MERGE_KEYS and isinstance(value, dict)
                and isinstance(shipped_value, dict)):
            combined = dict(shipped_value)
            combined.update(value)
            out[key] = combined
        else:
            out[key] = value
    return out


def _role_kind(r):
    """A roles.json entry's kind: its `kind`, else coordinator/verifier by name, else writer (pre-kind files)."""
    kind = str(r.get("kind") or "").strip().lower()
    if kind in ("coordinator", "verifier", "writer"):
        return kind
    name = str(r.get("name") or "").strip().lower()
    return name if name in CORE_ROLES else "writer"


def role_entries():
    """[roles.json role dicts] with a name, in file order."""
    roles = roles_defaults().get("roles")
    return [r for r in roles if isinstance(r, dict) and str(r.get("name") or "").strip()] \
        if isinstance(roles, list) else []


def writer_roles():
    """The writer role names of the installed crew (roles.json kind=writer), in file order; the shipped
    worker/content when roles.json has none."""
    names = tuple(str(r["name"]).strip().lower() for r in role_entries() if _role_kind(r) == "writer")
    return names or DEFAULT_WRITERS


def all_roles():
    """Every role of the installed crew: coordinator, the writers, verifier."""
    return ("coordinator",) + writer_roles() + ("verifier",)


def role_entry(role):
    """The roles.json dict for one role name, or {}."""
    want = (role or "").strip().lower()
    return next((r for r in role_entries() if str(r["name"]).strip().lower() == want), {})


def default_writer():
    """The writer a card falls back to when its role is unknown: the first writer of the crew."""
    return writer_roles()[0]


def budget_floor():
    val = roles_defaults().get("budget_floor_tokens")
    return val if isinstance(val, int) else BUDGET_FLOOR


def max_consecutive_failures():
    """Failed tool calls in a row after which a role's run is stopped (the plugin's thrash stop)."""
    val = roles_defaults().get("max_consecutive_failures")
    return val if isinstance(val, int) and val > 0 else MAX_CONSECUTIVE_FAILURES


def max_window_failures():
    """Failed tool calls among the last failure_window_calls after which a role's run is stopped: the thrash
    stop for a run whose failures are scattered between ok results, which the streak never sees."""
    val = roles_defaults().get("max_window_failures")
    return val if isinstance(val, int) and val > 0 else MAX_WINDOW_FAILURES


def failure_window_calls():
    val = roles_defaults().get("failure_window_calls")
    return val if isinstance(val, int) and val > 0 else FAILURE_WINDOW_CALLS


def default_budget(role):
    data = roles_defaults()
    for r in data.get("roles", []):
        if r.get("name") == role and isinstance(r.get("budget_tokens"), int):
            return r["budget_tokens"]
    val = data.get("default_budget_tokens")
    return val if isinstance(val, int) else DEFAULT_BUDGET


DEFAULT_BOARD = "default"
# Hermes's own slug rule (hermes_cli/kanban_db.py _BOARD_SLUG_RE): strict enough to stop traversal and separators.
SLUG_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def kanban_home():
    """Root the boards hang off, as Hermes's kanban_home(): HERMES_KANBAN_HOME, else the base home."""
    override = (os.environ.get("HERMES_KANBAN_HOME") or "").strip()
    return os.path.expanduser(override) if override else base_home()


def _valid_board_slug(candidate):
    """The slug Hermes would accept (stripped, lowercased, SLUG_RX), or "" for an empty or malformed one, so a
    stale or hand-edited `current` such as `../x` never becomes a path."""
    s = str(candidate or "").strip().lower()
    return s if SLUG_RX.match(s) else ""


def _board_holds_live_board(b_dir):
    """A named board dir is a board only with its board.json (Hermes's identity marker) and not archived: an
    archived board leaves a tombstone board.json that must not be revived. A malformed board.json still marks a
    board, as Hermes's read_board_metadata treats it."""
    meta = os.path.join(b_dir, "board.json")
    if not os.path.isfile(meta):
        return False
    try:
        with open(meta, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return True
    return not (isinstance(data, dict) and data.get("archived"))


def board_db_path(slug=None):
    """A board's kanban.db under kanban_home(), as Hermes's kanban_db_path(board=slug): `default` (or no slug)
    keeps <kanban home>/kanban.db, any other board <kanban home>/kanban/boards/<slug>/kanban.db. None for a
    malformed slug, so it never becomes a path."""
    s = _valid_board_slug(slug or DEFAULT_BOARD)
    if not s:
        return None
    if s == DEFAULT_BOARD:
        return os.path.join(kanban_home(), "kanban.db")
    return os.path.join(kanban_home(), "kanban", "boards", s, "kanban.db")


def board_is_live(slug):
    """`default` always is; another board only with its board.json and not archived (Hermes's board_exists plus
    the archived tombstone its get_current_board skips)."""
    s = _valid_board_slug(slug)
    if s == DEFAULT_BOARD:
        return True
    return bool(s) and _board_holds_live_board(os.path.join(kanban_home(), "kanban", "boards", s))


def live_boards():
    """Every live board that has a kanban.db: `default` first, then the named boards sorted, archived ones left
    out, in the order Hermes's list_boards() gives them."""
    found = [DEFAULT_BOARD] if os.path.exists(board_db_path(DEFAULT_BOARD)) else []
    root = os.path.join(kanban_home(), "kanban", "boards")
    try:
        names = sorted(os.listdir(root), key=str.lower)
    except OSError:
        names = []
    for name in names:
        if name != DEFAULT_BOARD and _valid_board_slug(name) == name and board_is_live(name) \
                and os.path.exists(board_db_path(name)):
            found.append(name)
    return found


def _db_holds_card(db, card_id):
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            return conn.execute("select 1 from tasks where id = ?", (card_id,)).fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def find_card_board(card_id):
    """The slug of the live board holding `card_id`, or None. Ids are random per board, so the first hit in
    live_boards() order is the card."""
    if not card_id:
        return None
    for slug in live_boards():
        if _db_holds_card(board_db_path(slug), card_id):
            return slug
    return None


def _norm_dir(path):
    """projects_db._normalize_path plus normcase: two Windows spellings of one folder differ only in case."""
    p = os.path.abspath(os.path.expanduser(str(path).strip()))
    return os.path.normcase(p.rstrip("/\\") or p)


def _project_rows():
    """(project id, bound board slug, folder) of every non-archived project folder in the OWNER profile's
    projects.db (a crew-* role profile's is empty), [] when there is none. Opened read-only: projects_db.connect()
    runs schema setup, a write this read must never make."""
    path = os.path.join(owner_home(), "projects.db")
    if not os.path.isfile(path):
        return []
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        try:
            return conn.execute("select p.id, p.board_slug, pf.path from project_folders pf join projects p "
                                "on p.id = pf.project_id where p.archived = 0").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def project_board(cwd=None):
    """(slug, source) of the board the owner's Hermes project for `cwd` names, or None.

    The project is matched as Hermes's projects_db.project_for_path matches it: a folder equal to or an ancestor of
    `cwd`, the deepest folder winning. Its bound board_slug counts while that board is live ("project"); an
    archived or missing one falls to a live board whose board.json carries the project's id ("project-board")."""
    rows = _project_rows()
    if not rows:
        return None
    target = _norm_dir(cwd or os.getcwd())

    def owns(folder):
        stem = _norm_dir(folder)
        return target == stem or target.startswith(stem.rstrip("/\\") + os.sep)

    owners = [r for r in rows if r[2] and owns(r[2])]
    if not owners:
        return None
    pid, bound, _ = max(owners, key=lambda r: len(_norm_dir(r[2])))
    bound = _valid_board_slug(bound)
    if bound and board_is_live(bound):
        return bound, "project"
    for slug in live_boards():
        try:
            with open(os.path.join(kanban_home(), "kanban", "boards", slug, "board.json"), encoding="utf-8-sig") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if slug != DEFAULT_BOARD and isinstance(meta, dict) and str(meta.get("project_id") or "") == str(pid):
            return slug, "project-board"
    return None


def _kanban_db_fallback():
    """The bare-interpreter resolver (no hermes_cli to ask), mirroring hermes_cli.kanban_db.kanban_db_path():
    HERMES_KANBAN_BOARD, then <kanban home>/kanban/current, each only for a valid slug naming a live board,
    else `default`, whose db stays at <kanban home>/kanban.db. None when the resolved file does not exist."""
    root = kanban_home()
    slug = DEFAULT_BOARD
    candidates = [os.environ.get("HERMES_KANBAN_BOARD") or ""]
    try:
        with open(os.path.join(root, "kanban", "current"), encoding="utf-8-sig") as fh:
            candidates.append(fh.read())
    except OSError:
        pass
    for cand in candidates:
        s = _valid_board_slug(cand)
        if s == DEFAULT_BOARD:
            break
        if s and _board_holds_live_board(os.path.join(root, "kanban", "boards", s)):
            slug = s
            break
    path = board_db_path(slug)
    return path if os.path.exists(path) else None


def _hermes_kanban_db_path():
    """hermes_cli.kanban_db.kanban_db_path() as a string, or None when hermes_cli is not importable here."""
    try:
        kb, _ = hermes_kb()
        return str(kb.kanban_db_path())
    except Exception:
        return None


# The board an owner call is scoped to (--board, or the board a named card lives on): resolve_board's step 2.
_BOARD = None


@contextlib.contextmanager
def on_board(slug):
    """Scope this process's board to `slug` for the block (no-op for None). A pin still wins inside it."""
    global _BOARD
    if not slug:
        yield
        return
    saved, _BOARD = _BOARD, slug
    try:
        yield
    finally:
        _BOARD = saved


def resolve_board(cwd=None, board=None):
    """(slug, db path or None, source): the one board resolver, in this order.

    1 "pin": a HERMES_KANBAN_DB / KANBAN_DB naming an existing file; workers and the proof board are isolated by it,
      so nothing outranks it. 2 "explicit": `board`, then on_board()'s scope, then CREW_BOARD; a malformed slug is
      refused, never guessed past. 3 a dispatched run (HERMES_KANBAN_TASK) skips the project lookup: its board is
      the dispatcher's. 4/5 "project" / "project-board": project_board(cwd). 6 "current": Hermes's own
      kanban_db_path() where hermes_cli is importable, else _kanban_db_fallback().

    A pin naming a file that does not exist yet still answers "pin" (kanban_db() then gives None): an isolated run
    must never fall through to a live board. An explicit slug naming no live board is refused like a malformed one."""
    pin = kanban_pin()
    if pin:
        return board_slug(pin), pin, "pin"
    want = str(board or _BOARD or os.environ.get("CREW_BOARD") or "").strip()
    if want:
        slug = _valid_board_slug(want)
        if not slug:
            raise ValueError("invalid board slug %r" % want)
        if not board_is_live(slug):
            raise ValueError("no live board %r" % slug)
        return slug, board_db_path(slug), "explicit"
    if not os.environ.get("HERMES_KANBAN_TASK"):
        found = project_board(cwd)
        if found:
            return found[0], board_db_path(found[0]), found[1]
    path = _hermes_kanban_db_path()
    if path is None:
        path = _kanban_db_fallback()
    return (board_slug(path) if path else DEFAULT_BOARD), path, "current"


def kanban_pin():
    """The HERMES_KANBAN_DB / KANBAN_DB path this process is pinned to (whether or not the file exists yet), or ''."""
    for path in (os.environ.get("HERMES_KANBAN_DB") or "", os.environ.get("KANBAN_DB") or ""):
        if path.strip():
            return path.strip()
    return ""


def pin_refusal(board=None, everything=False):
    """The refusal text when this process is pinned to one board file and the call reaches past it: every board
    (`everything`) or a board other than the pinned one. '' when there is no pin or the call stays on it."""
    pin = kanban_pin()
    if not pin:
        return ""
    if everything:
        return "this run is pinned to one board (%s): every-board reads and changes are refused" % pin
    same = os.path.normcase(os.path.realpath(board_db_path(board) or "")) == os.path.normcase(os.path.realpath(pin))
    if board and not same:
        return "this run is pinned to the board file %s: board %s is refused" % (pin, board)
    return ""


def kanban_db(board=None):
    """The crew's board file (resolve_board()), or None when it does not exist."""
    path = resolve_board(board=board)[1]
    return path if path and os.path.exists(path) else None


def safe_kanban_db():
    """kanban_db(), or None when CREW_BOARD names a malformed or dead board: for a module's import-time default,
    where a raise would break every import of it."""
    try:
        return kanban_db()
    except ValueError:
        return None


def board_argv(board=None):
    """`--board <slug>` for a `hermes kanban` call when crew's board is not the one Hermes picks by itself: a pin is
    inherited by the subprocess and "current" is Hermes's own answer, so both add nothing."""
    slug, _, source = resolve_board(board=board)
    return [] if source in ("pin", "current") else ["--board", slug]


def card_home_board(card_id):
    """The board to act on `card_id` through when it is not the resolved one, else None. A pin, an explicit board
    and a dispatched run are never second-guessed; otherwise a card missing from the resolved board is looked up on
    every live board, so an owner command that names a card reaches it wherever it lives."""
    if not card_id or os.environ.get("HERMES_KANBAN_TASK"):
        return None
    slug, _, source = resolve_board()
    if source in ("pin", "explicit"):
        return None
    db = kanban_db()
    if db and _db_holds_card(db, card_id):
        return None
    found = find_card_board(card_id)
    return found if found and found != slug else None


def board_slug(db=None):
    """The board name for the header, read off the same file kanban_db() picked, so the name and the cards
    shown can never disagree: <kanban home>/kanban/boards/<slug>/kanban.db -> slug, anything else -> default."""
    db = db or kanban_db() or ""
    parts = os.path.normpath(db).split(os.sep)
    if len(parts) >= 4 and parts[-4:-2] == ["kanban", "boards"] and parts[-1] == "kanban.db":
        return parts[-2]
    return DEFAULT_BOARD


def card_row(card_id, board=None):
    board = board or card_home_board(card_id)
    db = kanban_db(board) if board else kanban_db()
    if not db:
        return None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        row = conn.execute("select id, title, status, assignee, body from tasks where id = ?",
                           (card_id,)).fetchone()
        conn.close()
        return row
    except Exception:
        return None


def card_pin(card_id):
    """(model_override, provider_override) the card was created with, or ('', '')."""
    db = kanban_db()
    if not db:
        return "", ""
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        row = conn.execute("select model_override, provider_override from tasks where id = ?",
                           (card_id,)).fetchone()
        conn.close()
    except Exception:
        return "", ""
    return ((row or ("", ""))[0] or "", (row or ("", ""))[1] or "")


def field(body, key):
    m = re.search(r"^\s*%s:\s*(.+)$" % re.escape(key), body or "", re.M | re.I)
    return m.group(1).strip() if m else None


def is_crew_body(body):
    """A crew card carries a Coordinator: or Role: line in its body (render_body writes both)."""
    return bool(re.search(r"^\s*(Coordinator|Role):", body or "", re.M | re.I))


# A card opened without a proof carries this prose where the command belongs (render_body below).
# It is a note to the owner, never something to hand to a shell: every reader of "proof command"
# goes through proof_cmd() so none of them can mistake it for a command.
NO_PROOF_RX = re.compile(r"^\s*\(\s*none\b", re.I)


def proof_cmd(body):
    """The proof command a card body names, or '' - the '(none - ...)' template text is not one."""
    m = re.search(r"^\s*proof command:\s*(.+)$", body or "", re.M | re.I)
    cmd = m.group(1).strip() if m else ""
    return "" if not cmd or NO_PROOF_RX.match(cmd) else cmd


# Every proof seeds its live-board fixture cards with this in tasks.created_by and deletes them in a
# finally, so it is the one marker that says "this card belongs to a run that is in flight right now".
PROBE_OWNER = "probe"

# The assignee every fixture card carries. No Hermes profile answers to this name, and the dispatcher
# claims a card only when its assignee resolves to one (`_profile_exists_fn` in the host's
# kanban_db_dispatch), so a fixture can never be picked up and worked by a real agent: measured
# 2026-09-30, fixtures seeded 'ready' with assignee crew-worker started 20 real crew-worker sessions in
# 20 minutes, and one of those runs edited the crew's own script mid-proof.
FIXTURE_ASSIGNEE = "crew-probe"


def probe_card(created_by):
    """True for a card a proof seeded on the live board (created_by='probe')."""
    return (created_by or "").strip().lower() == PROBE_OWNER


def filter_probes(cards, include_probe=False):
    """The card list a whole-board pass walks: another run's probe cards are left alone.

    The three board-wide passes (heal, unstale, triage) run every few minutes on a schedule while a proof is
    seeding and asserting on its own probe cards. A scheduled pass acting on that fixture is how the proof
    fails on its own probe - a lifted card lifted again, a probe card no longer blocked - which reads as a
    defect in the change that shipped. A proof passes include_probe=True (its `--probe` flag) because those
    cards are its own; nobody else ever needs it.
    """
    if include_probe:
        return list(cards)
    return [c for c in cards if not probe_card(c.get("created_by"))]


# ------------------------------------------------------------------ contract


REQUIRED = [("goal", "GOAL"), ("artifact", "Artifact"), ("lands", "Lands at"),
            ("audience", "For"), ("done_when", "Done when"), ("proof_cmd", "proof command")]


VERIFY_MODES = ("proof", "independent")
PROOF_MODES = crew_safety.PROOF_MODES


def contract_proof_mode(body):
    """The intake's `Proof mode:` line (the owner's per-card safety choice): "safe", "brave" or "". It is read
    once, when the card opens, and lives on in the card's snapshot; the body line itself decides nothing."""
    mode = (field(body, "Proof mode") or "").strip().lower()
    return mode if mode in PROOF_MODES else ""


def contract_proof_approved(body):
    """The intake's `Proof approved: yes` line. It is read for the contract round-trip only: `finish_card` ignores
    it for a flagged command, so it never binds a hash to the snapshot - a flagged proof runs only after the
    owner answers `/crew-proof <card> brave`."""
    return (field(body, "Proof approved") or "").strip().lower() in ("yes", "true")


# `closeout`: a split child. It carries no proof command of its own; the parent's owner-confirmed proof runs in the
# plan's close-out card once every child is done. Only `run_plan(closeout_proof=...)` (crew code) opens one: it is
# not a choice of `open --verify`, and a spec file cannot ask for it.
CLOSEOUT_MODE = "closeout"


# A proof command that runs a script from a `.crew/` folder (`python3 /x/site/.crew/verify.py`). The verifier writes
# that script, never the writer, so such a card is always `Verify: independent`.
PROOF_SCRIPT_RX = re.compile(r"(?:^|[\s'\"=/])\.crew/")


def proof_script_cmd(cmd):
    return bool(PROOF_SCRIPT_RX.search(str(cmd or "")))


def coerce_verify(mode, cmd):
    """`proof` becomes `independent` when the proof command runs a `.crew/` script: the one place the rule lives
    (verify_mode reads it back from a card, default_verify writes it into a new one)."""
    return "independent" if mode == "proof" and proof_script_cmd(cmd) else mode


def verify_mode(body):
    """The card's `Verify:` line: "proof" (the writer proves it, the coordinator audits), "independent" (a
    verifier session runs it too), or "" for a card opened before the line existed. A `proof` card whose proof
    command runs a `.crew/` script reads as `independent` (coerce_verify), whatever its line says."""
    mode = (field(body, "Verify") or "").strip().lower()
    return coerce_verify(mode, proof_cmd(body)) if mode in VERIFY_MODES + (CLOSEOUT_MODE,) else ""


INPUTS_RX = re.compile(r"^[ \t]*Inputs:[ \t]*(.*)$", re.I)
INPUTS_MAX = 2000       # characters: longer pasted text goes in a file the owner names


def inputs_block(body):
    """(first line index, last line index + 1) of the `Inputs:` field in a body, or None: the field line and the
    `>` quoted lines right under it (short pasted text), the one contract field that spans lines."""
    lines = (body or "").splitlines()
    for i, line in enumerate(lines):
        if INPUTS_RX.match(line):
            end = i + 1
            while end < len(lines) and lines[end].lstrip().startswith(">"):
                end += 1
            return i, end
    return None


def contract_inputs(body):
    """The card's `Inputs:` material as text: the paths / URLs on the field line, then any quoted pasted text
    (`> ...` lines), one entry per line. '' when the card names none."""
    block = inputs_block(body)
    if not block:
        return ""
    lines = (body or "").splitlines()[block[0]:block[1]]
    head = INPUTS_RX.match(lines[0]).group(1).strip()
    return "\n".join(([head] if head else []) + [ln.strip() for ln in lines[1:]])


def render_inputs(text):
    """The `Inputs:` lines for a body: paths and URLs on the field line, every other line quoted with `> `."""
    entries = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not entries:
        return []
    head = "" if entries[0].startswith(">") else entries.pop(0)
    return ["Inputs: %s" % head if head else "Inputs:"] + [e if e.startswith(">") else "> " + e for e in entries]


def crew_script_paths(cmd):
    """The `.crew/` proof scripts a proof command names (absolute paths, crew_safety.SCRIPT_RX)."""
    import crew_safety
    return [p for p in crew_safety.SCRIPT_RX.findall(str(cmd or "")) if PROOF_SCRIPT_RX.search(p)]


def proof_script_taken(cmd):
    """The open card already proving itself with one of this command's `.crew/` scripts, or ''. Two cards on one
    script would judge each other's work and break each other's hash binding (2026-10-03: two /crew in one
    folder both pointed at <folder>/.crew/verify.py), so each card's script lives in its own folder."""
    mine = set(crew_script_paths(cmd))
    db = kanban_db()
    if not mine or not db:
        return ""
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        ids = [r[0] for r in conn.execute("select id from tasks where status not in ('done', 'archived')")]
        conn.close()
    except sqlite3.Error:
        return ""
    for cid in ids:
        if mine & set(crew_script_paths(proof_snapshot(cid) or "")):
            return cid
    return ""


def contract_gaps(c, allow_no_proof=False):
    gaps = []
    taken = proof_script_taken(c.get("proof_cmd"))
    if taken:
        gaps.append("proof command (its .crew/ script is already card %s's: give this card its own folder, "
                    "<landing folder>/.crew/<YYYYMMDD-HHMMSS>-<slug>/verify.py)" % taken)
    for key, label in REQUIRED:
        if key == "proof_cmd" and allow_no_proof:
            continue
        if not str(c.get(key) or "").strip():
            gaps.append(label)
    writers = writer_roles()
    if str(c.get("role") or "").strip().lower() not in writers:
        gaps.append("role (%s)" % " or ".join(writers))
    if str(c.get("verify") or "").strip().lower() not in ("",) + VERIFY_MODES + (CLOSEOUT_MODE,):
        gaps.append("Verify (proof or independent)")
    if len(str(c.get("inputs") or "")) > INPUTS_MAX:
        gaps.append("Inputs (pasted text over %d characters: ask the owner for a file path instead)" % INPUTS_MAX)
    refusal = pin_ceiling_refusal(c.get("role"), role_task_class(c.get("role")),
                                  model_class_of(c.get("provider"), c.get("model"), c.get("role")),
                                  c.get("allow_expensive"))
    if refusal and (c.get("model") or c.get("provider")):
        gaps.append(refusal)
    return gaps


def coordinator_id(session=None):
    """The coordinator that opened the card: profile plus the session it ran in.

    A card belongs to the coordinator that kicked it off, so the session has to be on the card, not
    just the role name. `session` is the session id when the caller knows it better than this process's
    environment (the plugin hook runs inside the gateway, where the session is a context variable).
    """
    sid = (session or os.environ.get("HERMES_SESSION_ID") or os.environ.get("HERMES_SESSION_KEY") or "").strip()
    return "%s/%s" % (current_profile(), sid or "no-session")


# The pointer a Hermes Desktop chat message ends with: chat cannot open an in-app route and Windows runs no dashboard
# server, so Desktop gets this plain line instead of a Crew Dashboard URL. One text for the card-open reply
# (__init__._link_line) and the watcher's ending message (crew_notify._text with md=True).
DESKTOP_LINE = "Open it in Crew: the Crew entry in the sidebar, or preview it with Ctrl+J"


def origin_id(value):
    """The chat that opened the card, `<platform>:<chat id>` (Zulip: `zulip:stream:<s>|<topic>`),
    kept verbatim. Only an explicit --origin sets it: a card opened by a worker, the CLI or a probe
    is not a chat's card and stays silent when it ends. A value with an empty platform or chat
    (an unset `$HERMES_SESSION_PLATFORM:$HERMES_SESSION_CHAT_ID` expansion) counts as none.
    """
    value = str(value or "").strip()
    platform, _, chat = value.partition(":")
    if not platform.strip() or not chat.strip():
        return ""
    return value


def parse_route(value):
    """The contract's `Route:` line -> (route class or '', model, provider).

    `auto` asks the router for a pick; `<model>/<provider>` pins by hand (the provider is the last
    path part, model ids carry slashes themselves); `none` or empty keeps the role profile's model."""
    value = str(value or "").strip()
    if not value or value.lower() == "none":
        return "", "", ""
    if value.lower() == "auto":
        return "auto", "", ""
    if "/" in value:
        model, _, provider = value.rpartition("/")
        if model.strip() and provider.strip():
            return "", model.strip(), provider.strip()
    return "", "", ""


def parse_contract(body):
    """The contract a card body (or the intake's `kanban_create` body) states, as the dict
    `contract_gaps` and `render_body` work on. The inverse of render_body for every contract field."""
    budget = re.search(r"\d[\d_,]*", field(body, "Budget") or "")
    units = [u.strip() for u in (field(body, "Units") or "").split("|") if u.strip()]
    if not units:  # the rendered form: a "Units (...):" header, then one "  - unit" line each
        inside = False
        for line in (body or "").splitlines():
            if line.startswith("Units ("):
                inside = True
            elif inside and re.match(r"^\s+-\s+\S", line):
                units.append(line.strip()[2:].strip())
            elif inside:
                break
    route, model, provider = parse_route(field(body, "Route"))
    return {
        "role": (field(body, "Role") or "").strip().lower(),
        "budget": int(re.sub(r"\D", "", budget.group(0))) if budget else None,
        "origin": field(body, "Origin") or "",
        "goal": field(body, "GOAL") or "",
        "artifact": field(body, "Artifact") or "",
        "lands": field(body, "Lands at") or "",
        "audience": field(body, "For") or "",
        "constraints": field(body, "Constraints") or "",
        "inputs": contract_inputs(body),
        "done_when": field(body, "Done when") or "",
        "proof_cmd": proof_cmd(body),
        "proof_mode": contract_proof_mode(body),
        "proof_approved": contract_proof_approved(body),
        "verify": (field(body, "Verify") or "").strip().lower(),
        "units": "|".join(units),
        "route": route, "model": model, "provider": provider,
        "builds_on": ", ".join(builds_on_ids(body)),
    }


# A plan child that runs `after` earlier siblings names them on this line (run_plan): the writer reads their
# completion summaries and comments before it starts. The ids come first, the instruction after BUILDS_ON_SEP.
BUILDS_ON_SEP = " - "


def builds_on_ids(body):
    """The card ids on the card's `Builds on:` line, [] when it has none."""
    value = (field(body, "Builds on") or "").split(BUILDS_ON_SEP)[0]
    return [x.strip() for x in value.split(",") if x.strip()]


def render_builds_on(ids):
    """The `Builds on:` line for a card that continues the work of the cards `ids` (a list or a comma string)."""
    ids = [x.strip() for x in (ids.split(",") if isinstance(ids, str) else ids or ()) if str(x).strip()]
    if not ids:
        return []
    return ["Builds on: %s%sread these cards' completion summaries and comments first (kanban_show): this card "
            "continues their work" % (", ".join(ids), BUILDS_ON_SEP)]


CONTRACT_KEY_RX = re.compile(
    r"^\s*(Role|Coordinator|Verifier|Verify|Budget|Origin|Route|GOAL|Artifact|Lands at|For|Constraints|Inputs|Units|"
    r"Builds on|Done when|proof command|Proof mode|Proof approved|Proof script)\s*:", re.I)


def unparsed_lines(body):
    """The non-empty lines of an intake body that are not a contract field line (a field written over
    several lines keeps its continuation here, so rebuilding the body from the parsed contract loses nothing)."""
    block = inputs_block(body)
    quoted = set(range(block[0] + 1, block[1])) if block else set()     # the Inputs field's own quoted lines
    return [ln.rstrip() for i, ln in enumerate((body or "").splitlines())
            if ln.strip() and i not in quoted and not CONTRACT_KEY_RX.match(ln)]


def default_verify(c):
    """`proof` when the card names a proof command (the writer proves it, the coordinator audits it),
    `independent` when it names none: a verifier has to judge it, there is nothing to re-run."""
    mode = str(c.get("verify") or "").strip().lower()
    if mode in VERIFY_MODES + (CLOSEOUT_MODE,):
        return coerce_verify(mode, c.get("proof_cmd"))
    if not str(c.get("proof_cmd") or "").strip():
        return "independent"
    return coerce_verify("proof", c.get("proof_cmd"))


def render_body(c):
    verifier = profile_prefix() + "verifier"
    origin = origin_id(c.get("origin"))
    mode = default_verify(c)
    lines = [
        "Role: %s" % c["role"],
        "Coordinator: %s" % (c.get("coordinator") or coordinator_id()),
        "Verifier: %s" % verifier,
        "Verify: %s" % mode,
        "Budget: %d tokens" % int(c["budget"]),
    ]
    if origin:
        lines.append("Origin: %s" % origin)
    if c.get("route"):
        lines.append("Route: %s" % c["route"])
    elif c.get("model") and c.get("provider"):
        lines.append("Route: %s/%s" % (c["model"], c["provider"]))
    lines += [
        "",
        "GOAL: %s" % c["goal"].strip(),
    ]
    for key, label in (("artifact", "Artifact"), ("lands", "Lands at"), ("audience", "For"),
                       ("constraints", "Constraints")):
        if str(c.get(key) or "").strip():
            lines.append("%s: %s" % (label, str(c[key]).strip()))
    lines += render_inputs(c.get("inputs"))
    lines += render_builds_on(c.get("builds_on"))
    units = [u.strip() for u in str(c.get("units") or "").split("|") if u.strip()]
    if units:
        lines += ["", "Units (one entry each in $HERMES_HOME/crew/progress/<card>.json):"]
        lines += ["  - %s" % u for u in units]
        lines += ["Mark a unit: crew_progress(card=<card id>, unit=\"<unit>\", result=\"pass\"|\"fail\", "
                  "evidence=\"<raw evidence>\")"]
    lines += ["", "Done when: %s" % c["done_when"].strip()]
    if str(c.get("proof_cmd") or "").strip():
        lines += ["", "proof command: %s" % c["proof_cmd"].strip()]
        if c.get("proof_mode") in PROOF_MODES:
            lines.append("Proof mode: %s" % c["proof_mode"])
        if c.get("proof_approved"):
            lines.append("Proof approved: yes")
    else:
        lines += ["", "proof command: (none - %s)" % (
            "the close-out card runs the split card's proof" if mode == CLOSEOUT_MODE
            else "the verifier asks for one before accepting")]
    if mode == CLOSEOUT_MODE:
        lines += [
            "",
            "Contract: one writer per card; state on disk, not in context. This card has no proof command of "
            "its own: it is one part of a split, and the split card's owner-confirmed proof runs in the close-out "
            "card once every part is done. Finish: kanban_complete(summary=...) with the artifact paths. "
            "kanban_request_review is refused. Budget is a hard stop.",
        ]
    elif mode == "proof":
        lines += [
            "",
            "Contract: one writer per card; state on disk, not in context. Nothing is done on the writer's "
            "word: the proof command is snapshotted when the card opens, `verdict` runs that snapshot and stores "
            "the raw output, and the coordinator runs it once more after the card is done. kanban_complete is "
            "refused without a PASS line for the proof command. Two failed verifications hand the card back to the "
            "coordinator, who decides. Budget is a hard stop.",
            "Finish: crew_verdict(card=<this card id>) (runs the proof command, writes "
            "$HERMES_HOME/crew/verdicts/<card>.jsonl, verdict PASS), then kanban_complete(summary=...) with the "
            "artifact paths and the raw proof output. No verifier session runs on this card; "
            "kanban_request_review is refused.",
        ]
    else:
        lines += [
            "",
            "Contract: one writer per card; state on disk, not in context. Nothing is done on the writer's "
            "word: %s runs the proof command itself and stores the raw output with its verdict. "
            "Two failed verifications hand the card back to the coordinator, who decides. kanban_complete is "
            "refused without a PASS line for the proof command run by the verifier. Budget is a hard stop." % verifier,
            "Finish: run the proof command yourself, then kanban_request_review(summary=..., "
            "reviewer=\"%s\"). Never kanban_complete this card yourself." % verifier,
            "Verifier, finish with: crew_verdict(card=<this card id>) (runs the proof, writes "
            "$HERMES_HOME/crew/verdicts/<card>.jsonl, verdict PASS). A verdict with no verdict file "
            "does not count.",
        ]
    if str(c.get("intake_notes") or "").strip():
        lines += ["", ADOPT_NOTES_HEAD] + ["> " + ln for ln in str(c["intake_notes"]).strip().splitlines()]
    worker_notes = [ln.rstrip() for ln in str(c.get("worker_notes") or "").strip().splitlines() if ln.strip()]
    if worker_notes:
        lines += ["", "Worker notes:"] + worker_notes
    return "\n".join(lines) + "\n"


def _kanban(args, timeout=120, board=None):
    return subprocess.run([hermes_bin(), "kanban"] + board_argv(board) + args, capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def _created_id(result):
    out = (result.stdout or "").strip()
    try:
        return json.loads(out).get("id")
    except Exception:
        m = re.search(r"Created\s+(t_[0-9a-f]+)", out)
        return m.group(1) if m else None


def create_card(title, body, assignee, skills=(), parents=(), max_runtime=DEFAULT_RUNTIME,
                initial_status=None, dry_run=False, model=None, provider=None, board=None):
    cmd = ["create", title[:120], "--assignee", assignee, "--max-runtime", max_runtime, "--json"]
    if model:
        cmd += ["--model", model]
        if provider:
            cmd += ["--provider", provider]
    for s in skills:
        cmd += ["--skill", s]
    for p in parents:
        cmd += ["--parent", p]
    if initial_status:
        cmd += ["--initial-status", initial_status]
    if dry_run:
        return {"dry_run": True, "argv": ["hermes", "kanban"] + board_argv(board) + cmd, "body": body}
    fd, path = tempfile.mkstemp(prefix="crew-card-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    try:
        with on_board(board):
            r = _kanban(cmd + ["--body-file", path])
    finally:
        os.unlink(path)
    cid = _created_id(r)
    if not cid:
        raise RuntimeError("kanban create failed: %s" % ((r.stderr or r.stdout or "").strip()[-300:]))
    return {"id": cid, "assignee": assignee, "title": title[:120]}


def profile_home_of(name):
    return base_home() if name == "default" else os.path.join(base_home(), "profiles", name)


def skill_in_home(home, name):
    root = os.path.join(home, "skills")
    for dirpath, dirnames, filenames in os.walk(root):
        if os.path.basename(dirpath) == name and "SKILL.md" in filenames:
            return True
        if dirpath.count(os.sep) - root.count(os.sep) >= 4:
            dirnames[:] = []
    return False


def skill_available(name):
    roots = [os.path.join(hermes_home(), "skills")]
    ext = _config_list("skills", "external_dirs")
    roots += [os.path.expanduser(p) for p in ext]
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            if os.path.basename(dirpath) == name and "SKILL.md" in filenames:
                return True
            if dirpath.count(os.sep) - root.count(os.sep) >= 4:
                dirnames[:] = []
    return False


def _config_list(section, key):
    path = os.path.join(hermes_home(), "config.yaml")
    out, state = [], 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh.read().splitlines():
                if state == 0 and re.match(r"^%s:\s*$" % section, line):
                    state = 1
                elif state == 1:
                    if line and not line.startswith(" "):
                        break
                    if re.match(r"^\s+%s:\s*$" % key, line):
                        state = 2
                elif state == 2:
                    m = re.match(r"^\s*-\s*(.+?)\s*$", line)
                    if m:
                        out.append(m.group(1).strip("'\""))
                    else:
                        break
    except OSError:
        pass
    return out


def router_path():
    """The one model router on this box (worker_route.py), wherever this profile can see it."""
    env = (os.environ.get("CREW_ROUTER") or "").strip()
    if env:  # an explicit setting wins, including when it points nowhere
        return env if os.path.isfile(env) else None
    for c in (os.path.join(hermes_home(), "scripts", "worker_route.py"),
              os.path.join(owner_home(), "scripts", "worker_route.py")):
        if os.path.isfile(c):
            return c
    return None


def router_plugin_path():
    """The free_first_router plugin dir, wherever this profile can see it."""
    env = (os.environ.get("CREW_ROUTER_PLUGIN") or "").strip()
    if env:  # an explicit setting wins, including when it points nowhere
        return env if os.path.isfile(os.path.join(env, "__init__.py")) else None
    for c in (os.path.join(hermes_home(), "plugins", "free_first_router"),
              os.path.join(owner_home(), "plugins", "free_first_router")):
        if os.path.isfile(os.path.join(c, "__init__.py")):
            return c
    return None


ROLE_TASK_CLASS = {"worker": "code", "content": "write", "verifier": "review"}


def role_task_class(role):
    """The task class the router is told for a card: what its role does, not how short its title is.
    A wall used to ask for "short" on every card, which is how a 205-call card got a short-answer model.
    roles.json `task_class` wins; the shipped map, then "code", are the fallbacks."""
    name = (role or "").strip().lower()
    tc = str(role_entry(name).get("task_class") or "").strip().lower()
    if tc in ("code", "write", "review"):
        return tc
    return ROLE_TASK_CLASS.get(name, "code")


def route_answer(task_class="code", label="", profile=None):
    """The router's raw answer for one card (crew_route_pick.py's JSON), or None when there is no router
    or it could not answer. `label` "parent" is an answer: nothing clears the agent floor."""
    rp = router_plugin_path()
    if not rp:
        return None
    text = "%s (task class: %s)" % ((label or "").strip(), task_class or "code")
    cmd = [sys.executable, os.path.join(HERE_SCRIPTS, "crew_route_pick.py"), "--text", text[:1200]]
    if profile:
        cmd += ["--profile", profile]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace")
    except subprocess.SubprocessError:
        return None
    out = (r.stdout or "").strip().splitlines()
    if not out:
        return None
    try:
        d = json.loads(out[-1])
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def route_pick(task_class="code", label="", no_log=False, profile=None):
    """One delegate-fit pick for one card: {provider, model, why, floor, menu_size}. None when there is no pick.

    A crew card runs an autonomous agent, so the pick comes from the router's own delegate menu
    (gateway / gemini / openrouter - the free hosts that can hold an agent's context) cut to the agent
    floor, through the free_first_router plugin's decider. ``provider`` is the Hermes provider id the
    worker profile can actually resolve ("ai-gateway"), never the router's internal host name ("groq" is
    not a provider any profile knows - pinning it kills the worker before it boots).
    """
    return pick_from_answer(route_answer(task_class, label, profile), task_class, label)


def pick_from_answer(d, task_class="code", label=""):
    """A usable pick out of the router's raw answer, or None ("parent", no model, no answer)."""
    if not d:
        return None
    label_out = d.get("label")
    if label_out in (None, "", "parent") or not d.get("provider") or not d.get("model"):
        return None
    return {"provider": d["provider"], "model": d["model"], "router_label": label_out,
            "paid": bool(d.get("paid")),
            "router_provider": d.get("router_provider"), "decider": d.get("decider"),
            "task_class": d.get("task_class") or task_class, "why": (d.get("why") or "")[:400],
            "floor": d.get("floor"), "menu_size": d.get("menu_size"),
            "label": (label or "")[:120]}


def wall_count(card_id, minutes=60):
    """Quota walls recorded on this card in the last N minutes (a completed run clears the count)."""
    db = kanban_db()
    if not db:
        return 0
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        row = conn.execute("select max(created_at) from task_events where task_id = ? "
                           "and kind = 'completed'", (card_id,)).fetchone()
        # a completed run clears the count: only walls strictly after it (and outside the window) count
        since = max(int(time.time()) - minutes * 60, int((row or [0])[0] or 0) + 1)
        n = conn.execute("select count(*) from task_events where task_id = ? and kind = 'quota_wall' "
                         "and created_at >= ?", (card_id, since)).fetchone()
        return int((n or [0])[0] or 0)
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def reroute_after_wall(card_id, model=None, provider=None, reason="quota wall",
                       max_walls=2, force_pick=None):
    """A quota wall on this card's model: count it, then move the card to a model that can carry it.

    The pick is asked with the agent floor (crew_route_pick.py), so a wall never lands a card on a model
    that cannot run an agent. Three outcomes:
      - a floor model is live: the card is re-pinned on it ("rerouted");
      - the router answers "parent" (nothing clears the floor) and the card carries a pin: the pin is cleared
        (`hermes kanban set-model <id>`, which clears model and provider together) so the role profile's own
        model runs, and the hold on the dead model is lifted ("unpinned");
      - no pin to clear (the wall is on the profile's own model) or no router: the kernel's
        rate_limit_cooldown holds the card ("counted"); the second wall blocks it as `transient`, the kind
        the coordinator loop handles, instead of asking the owner.
    The next run starts with the previous work handed over."""
    db = kanban_db()
    if not db or not card_id:
        return {"action": "skipped", "why": "no kanban db or no card"}
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        row = conn.execute("select model_override, provider_override, assignee, title, body "
                           "from tasks where id = ?", (card_id,)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    if not row:
        return {"action": "skipped", "why": "unknown card %s" % card_id}
    cur_model, cur_prov, assignee, title, body = row
    spent_model = model or cur_model or ""
    spent_prov = provider or cur_prov or ""
    stalls = wall_count(card_id) + 1
    _append_card_event(card_id, "quota_wall",
                       {"model": spent_model, "provider": spent_prov, "reason": reason[:200],
                        "wall_number": stalls, "run": kanban_run_id()})
    spent_pool = card_pool(assignee, spent_prov or cur_prov, spent_model or cur_model)
    usage_wall = bool(spent_pool) and spent_pool != "free" and (
        "usage limit" in (reason or "").lower() or "go usage limit" in (reason or "").lower()
        or "go usage limit" in str(model or "").lower() or "go usage limit" in str(reason or "").lower())
    if not usage_wall and spent_pool and spent_pool != "free" and reason == "quota wall":
        # The hook's default reason must not hide a paid wall: a 429/quota error on a paid-pool model
        # is the shared-allowance wall until proven otherwise. Explicit non-wall reasons (auth,
        # context, ...) keep the old cross-model reroute.
        usage_wall = True
    answer = None
    if force_pick:
        pick = force_pick
    else:
        answer = route_answer(role_task_class(field(body, "Role")), title or (body or "")[:200],
                              profile=assignee)
        pick = pick_from_answer(answer, role_task_class(field(body, "Role")), title)
    floor_holds_none = bool(answer) and answer.get("label") == "parent"
    same = (not pick) or (pick.get("model") == cur_model and pick.get("provider") == cur_prov) \
        or (spent_model and pick.get("model") == spent_model)
    pool_rejected = False
    if pick and not same and usage_wall:
        pick_pool = card_pool(assignee, pick.get("provider"), pick.get("model"))
        if pick_pool == spent_pool:
            pick = None
            same = True
            pool_rejected = True
    if pick and not same:
        apply_route(card_id, pick)
        # the hold on this card was for the dead model: with a fresh pin it must not stand
        release_hold(card_id)
        _append_card_event(card_id, "reroute",
                           {"from_model": cur_model, "from_provider": cur_prov,
                            "to_model": pick["model"], "to_provider": pick["provider"],
                            "floor": pick.get("floor"), "menu_size": pick.get("menu_size"),
                            "why": "quota wall on %s/%s; %s" % (spent_prov, spent_model,
                                                                pick.get("why") or "")[:300]})
        return {"action": "rerouted", "to": pick, "wall_number": stalls}
    if floor_holds_none and cur_model and not pool_rejected:
        why = ("quota wall on %s/%s and no live model clears the agent floor (%s): the pin is cleared, the "
               "role profile's own model runs" % (spent_prov or "?", spent_model or "?",
                                                  (answer.get("why") or "")[:160]))
        r = _kanban(["set-model", card_id])
        if r.returncode == 0:
            release_hold(card_id)
            _append_card_event(card_id, "reroute",
                               {"from_model": cur_model, "from_provider": cur_prov, "to_model": None,
                                "to_provider": None, "floor": answer.get("floor"),
                                "menu_size": answer.get("menu_size"), "why": why[:300]})
            return {"action": "unpinned", "why": why, "wall_number": stalls, "rc": 0}
        return {"action": "error", "why": "set-model failed: %s" % (r.stderr or r.stdout or "").strip()[-200:],
                "rc": r.returncode, "wall_number": stalls}
    if stalls >= max_walls:
        if usage_wall:
            why = (("the worker model %s/%s hit its usage wall in allowance pool %s, and no free-pool "
                    "model is allowed for this card - it is stopped here until the allowance resets "
                    "instead of spinning on a paid sibling" % (spent_prov or "?", spent_model or "?", spent_pool))
                   + ("; " + str(reason)[:160] if reason and reason != "quota wall" else ""))
        else:
            why = ("the worker model %s/%s hit its quota wall %d time(s) and the router has no other "
                   "model for this card - it is stopped here instead of spinning"
                   % (spent_prov or "?", spent_model or "?", stalls))
        r = _kanban(["block", card_id, "--kind", "transient", why[:400]])
        return {"action": "blocked", "why": why, "rc": r.returncode, "wall_number": stalls}
    return {"action": "counted", "wall_number": stalls,
            "why": "no alternative pick yet; the card keeps its model"}


def _append_card_event(card_id, kind, payload, run_id=None, db=None):
    """The crew's one audit-event writer (origin, brief, route, reroute, quota_wall, hold_released, crew_decision,
    self_heal, handoff). Hermes has no public call that appends an event of a kind of its own, so this is the
    single place the crew inserts into task_events: append-only rows of crew-namespaced kinds that no kernel
    invariant reads (status, claims, counters and links are never touched here; every state change goes through
    `hermes kanban` or hermes_cli.kanban_db)."""
    db = db or kanban_db()
    if not db:
        return False
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute("insert into task_events (task_id, run_id, kind, payload, created_at) "
                     "values (?,?,?,?,?)",
                     (card_id, run_id, kind, json.dumps(payload), int(time.time())))
        conn.commit()
    finally:
        conn.close()
    return True


def hermes_root():
    """Hermes's source tree: HERMES_AGENT_DIR, HERMES_SRC (the proofs' name for it), this home's, then the default."""
    for path in (os.environ.get("HERMES_AGENT_DIR"), os.environ.get("HERMES_SRC"),
                 os.path.join(base_home(), "hermes-agent"), os.path.join(default_home(), "hermes-agent")):
        if path and os.path.isdir(path):
            return path
    return os.path.join(default_home(), "hermes-agent")


def venv_python(venv):
    """The interpreter inside a venv directory ("" when it is not there): Scripts\\python.exe on Windows,
    bin/python elsewhere. The one venv lookup; nothing else names either layout."""
    rel = ("Scripts", "python.exe") if IS_WINDOWS else ("bin", "python")
    py = os.path.join(str(venv), *rel)
    return py if os.path.exists(py) else ""


def venv_site_packages(venv):
    """The site-packages directories of a venv directory: Lib\\site-packages on Windows,
    lib/python*/site-packages elsewhere. Only ones that exist."""
    if IS_WINDOWS:
        found = [os.path.join(str(venv), "Lib", "site-packages")]
    else:
        found = sorted(glob.glob(os.path.join(glob.escape(str(venv)), "lib", "python*", "site-packages")))
    return [p for p in found if os.path.isdir(p)]


def hermes_python(root=None):
    """Path of a python that can import hermes_cli, or "". Order: the package manager's committed venv (the
    layout where the gateway runs under a bare interpreter and Hermes's dependencies live in a venv it
    commits), then the legacy in-tree venv/ or .venv/, then nothing."""
    root = root or hermes_root()
    added = root not in sys.path
    if added:
        sys.path.insert(0, root)
    try:
        from pm.environments import committed_venv
        venv = committed_venv(Path(root))
        if venv:
            py = venv_python(venv)
            if py:
                return py
    except Exception:       # an older Hermes has no pm module; fall through to the legacy venvs
        pass
    finally:
        if added and root in sys.path:
            sys.path.remove(root)
    for d in ("venv", ".venv"):
        py = venv_python(os.path.join(root, d))
        if py:
            return py
    return ""


def hermes_kb():
    """(hermes_cli.kanban_db, hermes_cli.kanban_db_connect) or a RuntimeError naming the missing interpreter.
    The few kernel calls with no `hermes kanban` command (leaving triage with a body, clearing a stale failure)
    need Hermes's own python; `main` re-executes under it when a script was started with another one."""
    root = hermes_root()
    if root not in sys.path and os.path.isdir(root):
        sys.path.append(root)       # the editable install maps hermes_cli but not the root modules it imports
    try:
        from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    except ImportError as exc:
        raise RuntimeError("hermes_cli is not importable from this python (%s); run under the Hermes python" % exc)
    return kb, kbc


def kb_conn(db=None):
    """A kernel connection to the crew's board (the file kanban_db() names unless `db` says), for
    hermes_cli.kanban_db calls."""
    from pathlib import Path
    kb, kbc = hermes_kb()
    db = db or kanban_db()
    if not db:
        raise RuntimeError("no kanban db")
    return kb, kbc.connect(Path(db))


def apply_route(card_id, pick, pin=True):
    """Pin the card's worker to the model the router chose, and record why on the card.

    `pin=False` only records the `route` event: the intake's kanban_create already created the card
    with the model and provider, so the dispatcher can not spawn it on the profile's model first."""
    if not pick or not card_id:
        return False
    if pin:
        # the kernel's own call: it validates the pair, refuses an archived card and records model_override_set
        r = _kanban(["set-model", card_id, pick["model"]] + (["--provider", pick["provider"]] if pick.get("provider") else []))
        if r.returncode != 0:
            return False
    return _append_card_event(card_id, "route", {
        "provider": pick["provider"], "model": pick["model"], "task_class": pick.get("task_class"),
        "floor": pick.get("floor"), "menu_size": pick.get("menu_size"), "why": pick.get("why"),
        "by": current_profile(), "ts": time.time()})


def repin_model_for_review(card_id):
    """Before a `Verify: independent` card goes to its verifier: the writer's model pin is not the verifier's.

    The dispatcher starts a review run with the card's `model_override`, so the writer's pick (made for code or
    writing) would otherwise carry over. The router is asked for a `review` pick over the same agent floor the
    writers get and the card is pinned to it; when nothing clears the floor the pin is cleared with the kernel's
    own `set-model` and the verifier profile's model runs. Returns {"action": "pinned"|"cleared"|"unchanged",...}."""
    row = card_row(card_id)
    if not row:
        return {"action": "unchanged", "why": "unknown card"}
    body = row[4]
    if verify_mode(body) != "independent":
        return {"action": "unchanged", "why": "not an independent-verification card"}
    cur_model, cur_prov = card_pin(card_id)
    verifier = role_profile("verifier")
    answer = route_answer(role_task_class("verifier"), row[1] or (body or "")[:200], profile=verifier)
    pick = pick_from_answer(answer, role_task_class("verifier"), row[1])
    if pick:
        if (pick["model"], pick["provider"]) != (cur_model, cur_prov):
            apply_route(card_id, pick)
        return {"action": "pinned", "to": pick}
    if cur_model:
        r = _kanban(["set-model", card_id])
        if r.returncode == 0:
            _append_card_event(card_id, "route", {"provider": None, "model": None, "task_class": "review",
                                                  "floor": (answer or {}).get("floor"),
                                                  "menu_size": (answer or {}).get("menu_size"),
                                                  "why": "the writer's pin is not the verifier's: cleared, the "
                                                         "verifier profile's own model runs",
                                                  "by": current_profile(), "ts": time.time()})
            return {"action": "cleared"}
        return {"action": "error", "why": (r.stderr or r.stdout or "").strip()[-200:]}
    return {"action": "unchanged", "why": "no pin to clear and no router pick"}


# ---- the skills a card's run force-loads, per lane
# The kernel keeps ONE skills list per card (tasks.skills) and every run loads it: the dispatcher's review lane only
# adds sdlc-review (hermes_cli/kanban_db_dispatch.py, gateway/session_kanban.py). A card opened with the writer's
# crew-role-<role> would hand that skill to its verifier and never crew-verifier. So the list follows the lane: the
# verifier's skill when the card goes to review (repin_for_review, called by the kanban_request_review guard and by
# send_to_verifier), the writer's again once the verifier's session has started (its crew_verdict run) or the card is
# handed back (hand_to_writer). A skill only counts at session start, so swapping it mid-run changes nothing for it.
VERIFIER_SKILL = "crew-verifier"


def card_skills_now(card_id, db=None):
    """The skills the kernel stores for the card (tasks.skills), [] when none."""
    rows = q_db(db or kanban_db(), "select skills from tasks where id = ?", (card_id,)) if (db or kanban_db()) else []
    try:
        data = json.loads((rows[0][0] if rows else None) or "[]")
    except (TypeError, ValueError):
        return []
    return [str(s) for s in data if s] if isinstance(data, list) else []


def review_skills():
    """What a verifier run force-loads: crew-verifier when it resolves for the verifier profile, else nothing (a
    forced skill that resolves nowhere makes the run refuse to start)."""
    home = profile_home_of(role_profile("verifier"))
    return [VERIFIER_SKILL] if skill_in_home(home, VERIFIER_SKILL) or skill_available(VERIFIER_SKILL) else []


def _skills_lane(card_id, db=None):
    """The lane of the newest skills swap on the card ('review' or 'writer'), '' when it was never swapped."""
    rows = q_db(db or kanban_db(), "select payload from task_events where task_id = ? and kind = 'crew_skills' "
                                   "order by id desc limit 1", (card_id,))
    try:
        return str(json.loads(rows[0][0] or "{}").get("lane") or "") if rows else ""
    except (TypeError, ValueError, AttributeError):
        return ""


def set_card_skills(card_id, skills, lane):
    """Write the card's force-loaded skills. The kernel has no verb for it (create takes --skill once), so this is one
    UPDATE in the kernel's own write transaction, plus a `crew_skills` event saying which lane it is for."""
    before = card_skills_now(card_id)
    kb, conn = kb_conn()
    try:
        with kb.write_txn(conn):
            conn.execute("update tasks set skills = ? where id = ?", (json.dumps(list(skills)), card_id))
    finally:
        conn.close()
    _append_card_event(card_id, "crew_skills", {"lane": lane, "skills": list(skills), "was": before,
                                                "by": current_profile(), "ts": time.time()})
    return list(skills)


def skills_for_review(card_id):
    """The verifier's skill list on a `Verify: independent` card about to go to review. The new list, or None when
    nothing changed."""
    row = card_row(card_id)
    if not row or verify_mode(row[4]) != "independent":
        return None
    want = review_skills()
    if card_skills_now(card_id) == want and _skills_lane(card_id) == "review":
        return None
    return set_card_skills(card_id, want, "review")


def skills_for_writer(card_id):
    """Undo a review swap: the writer's crew-role-<role> skill again. Only a card this code swapped is touched
    (its newest `crew_skills` event is the review lane). The new list, or None."""
    row = card_row(card_id)
    if not row or _skills_lane(card_id) != "review":
        return None
    role = (field(row[4], "Role") or "").strip().lower()
    role = role if role in writer_roles() else default_writer()
    return set_card_skills(card_id, card_skills(role_profile(role), role), "writer")


def repin_for_review(card_id):
    """Everything a `Verify: independent` card needs before its verifier runs: the verifier's model pin
    (repin_model_for_review) and the verifier's skill instead of the writer's (skills_for_review). Returns the pin
    result with `skills` set to the new list when it changed."""
    res = repin_model_for_review(card_id)
    try:
        swapped = skills_for_review(card_id)
    except Exception as exc:  # noqa: BLE001 - a skill list that could not be swapped must not stop the review
        res = dict(res, skills_error=str(exc)[:200])
    else:
        if swapped is not None:
            res = dict(res, skills=swapped)
    return res


def session_env(get=None):
    """Where this card is being opened from: the chat (if any) and the session id, always.

    `get(name)` replaces the process environment as the source (the plugin hook passes the gateway's
    per-request session variables, which are not in os.environ)."""
    get = get or (lambda name: os.environ.get(name))
    plat = (get("HERMES_SESSION_PLATFORM") or "").strip()
    chat = (get("HERMES_SESSION_CHAT_ID") or "").strip()
    sess = (get("HERMES_SESSION_ID") or get("HERMES_SESSION") or "").strip()
    kind = (get("HERMES_SESSION_CHAT_TYPE") or "").strip()
    origin = ""
    if plat and chat:
        origin = "%s:%s" % (plat, chat)
    return {"origin": origin, "platform": plat, "chat": chat, "chat_type": kind, "session": sess,
            "by": current_profile()}


def record_origin(card_id, env=None, note="", proof_cmd=None, proof_mode=None, proof_approved=False):
    """Always write down where this card came from - chat or not - so the loop can be closed.

    The opening session is recorded even when it is a CLI session with no chat: a card whose origin
    has no chat still has a session that must be told, and a card the decomposer later creates under
    it inherits this record (see origin_of).
    """
    env = env or session_env()
    db = kanban_db()
    if not db or not card_id:
        return False
    payload = dict(env)
    payload.update({"ts": time.time(), "note": note[:200]})
    if proof_cmd is not None:  # the proof command as the card opened: the only one a PASS line can be for
        payload["proof_cmd"] = str(proof_cmd).strip()
    if proof_mode in PROOF_MODES:  # the owner's per-card safety choice (crew_safety)
        payload["proof_mode"] = proof_mode
    if proof_approved and str(proof_cmd or "").strip():  # the owner's yes to THIS flagged command, by hash
        payload["approved_flagged"] = crew_safety.cmd_hash(proof_cmd)
    return _append_card_event(card_id, "origin", payload)


def own_origin(db, card_id):
    """This card's own origin record: the 'origin' event first, then its body's Origin: line."""
    row = qone_db(db, "select payload from task_events where task_id = ? and kind = 'origin' "
                      "order by created_at limit 1", (card_id,))
    if row:
        try:
            data = json.loads(row[0] or "{}")
        except ValueError:
            data = {}
        if data.get("origin") or data.get("session"):
            return data
    body = qone_db(db, "select body from tasks where id = ?", (card_id,))
    body = (body or [None])[0] or ""
    m = re.search(r"^\s*Origin:\s*(.+?)\s*$", body, re.M)
    if m:
        return {"origin": m.group(1), "session": "", "inherited_from": ""}
    return {}


def ancestors(db, card_id, max_hops=6):
    """The cards this one came from: task_links parents first, then the decomposer's own record."""
    seen, frontier, out = {card_id}, [card_id], []
    for _ in range(max_hops):
        nxt = []
        for cid in frontier:
            for r in q_db(db, "select parent_id from task_links where child_id = ?", (cid,)):
                if r[0] and r[0] not in seen:
                    seen.add(r[0])
                    out.append(r[0])
                    nxt.append(r[0])
            for r in q_db(db, "select payload from task_events where task_id = ? and kind = 'created'",
                          (cid,)):
                try:
                    data = json.loads(r[0] or "{}")
                except ValueError:
                    continue
                src = data.get("from_decompose_of")
                if src and src not in seen:
                    seen.add(src)
                    out.append(src)
                    nxt.append(src)
        if not nxt:
            break
        frontier = nxt
    return out


def origin_of(card_id, max_hops=6):
    """(origin dict, card it came from, hops) for a card, inheriting up the chain when it has none."""
    db = kanban_db()
    if not db or not card_id:
        return {}, "", 0
    mine = own_origin(db, card_id)
    if mine:
        return mine, card_id, 0
    for hops, cid in enumerate(ancestors(db, card_id, max_hops), start=1):
        found = own_origin(db, cid)
        if found:
            found = dict(found)
            found["inherited"] = True
            return found, cid, hops
    return {}, "", 0


def qone_db(db, sql, args=()):
    rows = q_db(db, sql, args)
    return rows[0] if rows else None


def q_db(db, sql, args=()):
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def release_hold(card_id, clear_error=True):
    """Lift the dispatcher's hold on a card the crew has moved to a fresh model.

    The respawn guard skips a card whose last_failure_error carries a quota/auth error, which is
    right while the card is still pinned to the dead model - and wrong the moment the crew re-pins
    it. The kernel's own reset (`_clear_failure_counter`, what complete_task and a reassign to a new profile
    call) clears that stale error and the failure streak with it: a new model is a fresh streak. There is no
    public command for a ready card (`unblock` only takes blocked ones), so this is the one private kernel
    function the crew calls.
    """
    if not kanban_db() or not card_id:
        return False
    if clear_error:
        kb, conn = kb_conn()
        try:
            kb._clear_failure_counter(conn, card_id)
        finally:
            conn.close()
    _append_card_event(card_id, "hold_released", {"cleared_failure_error": bool(clear_error),
                                                  "by": current_profile(), "ts": time.time()})
    return True


def record_brief(card_id, text, source="owner", origin=None):
    """Store the owner's own words on the card, so the card view can show the brief above the
    coordinator: the page then reads from the /crew invocation to the close-out."""
    db = kanban_db()
    if not db or not text:
        return False
    return _append_card_event(card_id, "brief", {"text": text, "source": source, "by": current_profile(),
                                                 "origin": origin or "", "ts": time.time()})


def prepare_contract(c, allow_no_proof=False):
    """A contract ready to become a card: role normalised, gaps refused (ValueError), budget defaulted
    and raised to the floor. The one place the intake tool guard and `open_card` agree on what a card is."""
    c = dict(c)
    c["role"] = (c.get("role") or "").strip().lower()
    gaps = contract_gaps(c, allow_no_proof)
    if gaps:
        raise ValueError("contract incomplete, missing: " + ", ".join(gaps))
    if not c.get("budget"):
        c["budget"] = default_budget(c["role"])
    # A worker's first API call already carries the role prompt and the tool list (install.py --check
    # prints the measured size per role against roles.json prompt_budget_tokens). A budget under the
    # floor guarantees the card stops on "budget exhausted" before it does any work, so raise it and
    # say so.
    floor = budget_floor()
    if int(c["budget"]) < floor:
        c["budget"] = floor
        c["budget_note"] = ("budget raised to the floor %d tokens: every worker call carries the role "
                            "prompt and tool list, a smaller budget fails before the work starts" % floor)
    return c


def card_skills(assignee, role):
    """The role skill to force-load, or [] when it resolves nowhere (a forced skill that resolves
    nowhere makes the worker refuse to start): installed in the assignee's home or reachable from this one."""
    skill = "crew-role-%s" % role
    return [skill] if skill_in_home(profile_home_of(assignee), skill) or skill_available(skill) else []


def finish_card(card_id, c, assignee, env=None, pick=None, pinned=False):
    """Everything a new card gets after it exists: units file, route record, origin, brief.

    Shared by `open_card` (`crew_card.py open`, which creates the card through `hermes kanban create`)
    and the plugin's post_tool_call hook (the intake's `kanban_create`). `pinned` says the card was
    created with its model and provider already (the hook's case), so only the `route` event is written;
    `pick` is the router pick behind that pin, when there was one."""
    res = {}
    units = [u.strip() for u in str(c.get("units") or "").split("|") if u.strip()]
    if units:
        res["units"] = units
        res["progress_file"] = start_progress(card_id, units)
    if c.get("route") and pick is None and not pinned:
        pick = route_pick(role_task_class(c.get("role")), c.get("title") or c.get("goal") or "", profile=assignee)
    if pick:
        key, ceiling = ceiling_for(c.get("role"), role_task_class(c.get("role")))
        cls = model_class_of(pick.get("provider"), pick.get("model"), c.get("role"))
        if pin_ceiling_refusal(c.get("role"), role_task_class(c.get("role")), cls, c.get("allow_expensive")):
            res["ceiling_refused"] = pin_ceiling_refusal(c.get("role"), role_task_class(c.get("role")),
                                                         cls, c.get("allow_expensive"))
        else:
            apply_route(card_id, pick, pin=not pinned)
            res["route"] = pick
            if key and str(c.get("allow_expensive") or "").strip():
                _append_card_event(card_id, "expensive_pin", {
                    "provider": pick.get("provider"), "model": pick.get("model"),
                    "model_class": cls, "ceiling_key": key, "ceiling": ceiling,
                    "reason": str(c["allow_expensive"]).strip()[:200],
                    "by": current_profile(), "ts": time.time()})
    # The intake's `Proof mode:` / `Proof approved:` lines are model-written, so they are honoured only when the
    # command would not be flagged in safe mode. A flagged command records no consent here: it runs only through
    # the owner's /crew-proof answer. This is what stops a prompt-injected intake from writing brave or an approval.
    proof_mode = c.get("proof_mode")
    proof_approved = bool(c.get("proof_approved"))
    if (proof_mode == "brave" or proof_approved) and c.get("proof_cmd"):
        if not crew_safety.check_proof(c.get("proof_cmd"), "safe")[0]:
            proof_mode, proof_approved = None, False
    record_origin(card_id, env=env, note=c.get("title") or c.get("goal") or "",
                  proof_cmd=c.get("proof_cmd") or "", proof_mode=proof_mode,
                  proof_approved=proof_approved)
    if c.get("brief"):
        res["brief_recorded"] = record_brief(card_id, c["brief"], source=c.get("brief_source") or "owner",
                                             origin=c.get("origin"))
    return res


def open_card(c, dry_run=False, allow_no_proof=False, parents=(), initial_status=None):
    c = prepare_contract(c, allow_no_proof)
    assignee = c.get("assignee") or role_profile(c["role"])
    skills = card_skills(assignee, c["role"])
    title = c.get("title") or c["goal"]
    res = create_card(title, render_body(c), assignee, skills, parents or c.get("parents") or (),
                      model=c.get("model"), provider=c.get("provider"), initial_status=initial_status,
                      max_runtime=c.get("max_runtime") or DEFAULT_RUNTIME, dry_run=dry_run)
    card_id = res.get("id")
    if card_id and not dry_run:
        done = finish_card(card_id, c, assignee)
        if done.get("units"):
            print("units file: %s (%d unit(s))" % (done["progress_file"], len(done["units"])))
        res.update(done)
    res.update({"role": c["role"], "budget": c["budget"], "proof_cmd": c.get("proof_cmd")})
    if c.get("budget_note"):
        res["budget_note"] = c["budget_note"]
    return res


def plan_order(children):
    """Each child's `after` (1-based indices of EARLIER siblings it waits for) as a list of sorted index lists, one
    per child. A forward reference, a self reference, an index outside the plan or a non-integer is refused with a
    ValueError naming the child: only an earlier sibling can be waited for, so the order can never cycle."""
    order = []
    for i, ch in enumerate(children, 1):
        name = "child %d (%s)" % (i, str(ch.get("title") or ch.get("goal") or "untitled")[:60])
        after = ch.get("after")
        if after in (None, [], ()):
            order.append([])
            continue
        if not isinstance(after, (list, tuple)):
            raise ValueError("%s: `after` must be a list of earlier child numbers (1-based), got %r" % (name, after))
        seen = []
        for j in after:
            if isinstance(j, bool) or not isinstance(j, int):
                raise ValueError("%s: `after` takes child numbers (1-based integers), got %r" % (name, j))
            if j < 1 or j > len(children):
                raise ValueError("%s: `after` names child %d, the plan has children 1-%d" % (name, j, len(children)))
            if j == i:
                raise ValueError("%s: `after` names the child itself" % name)
            if j > i:
                raise ValueError("%s: `after` names child %d, a later child; only earlier children can be waited for"
                                 % (name, j))
            if j not in seen:
                seen.append(j)
        order.append(sorted(seen))
    return order


CLOSEOUT_MECHANICAL = "mechanical"


def mechanical_closeout(body):
    """A plan close-out card the coordinator loop closes itself (its `Close-out: mechanical` line): its proof is a
    plain command, so no session is spawned for it; run_plan opens it blocked and crew_coordinator runs the verdict
    once every child is done. A `Verify: independent` close-out (a `.crew/` script proof) is never mechanical."""
    return ((field(body, "Role") or "").strip().lower() == "coordinator"
            and (field(body, "Close-out") or "").strip().lower().startswith(CLOSEOUT_MECHANICAL))


def run_plan(spec, dry_run=False, closeout_proof=None):
    """Parent contract card, children (parallel, or after earlier siblings), coordinator close-out.

    `closeout_proof` (crew code only, never read from the spec) is the owner-confirmed proof of a split card.
    Given, the children carry no proof command of their own (`Verify: closeout`) and the close-out card runs
    the children check and then this proof, so the tree is closed by a command the owner confirmed.

    A child's optional `after` lists earlier siblings (1-based) it waits for: the kernel links them as its parents,
    so it becomes ready only when they are done, and its body names them on a `Builds on:` line.

    The close-out of a plain proof is mechanical: opened blocked (the kernel's initial block is sticky, so neither the
    dispatcher nor recompute_ready ever starts a session for it) and closed by the coordinator loop's own verdict run.
    A `.crew/` script proof keeps the session that hands it to the verifier."""
    children = [dict(ch) for ch in (spec.get("children") or [])]
    if not children:
        raise ValueError("plan has no children")
    order = plan_order(children)
    for ch in children:
        ch.pop("after", None)
        ch.pop("builds_on", None)       # only run_plan writes it, from `after`
        if closeout_proof:
            ch["verify"], ch["proof_cmd"] = CLOSEOUT_MODE, ""
        elif str(ch.get("verify") or "").strip().lower() == CLOSEOUT_MODE:
            raise ValueError("a child cannot skip its proof outside a split")
    arts = [str(ch.get("artifact") or "").strip().lower() for ch in children]
    dup = sorted(set(a for a in arts if a and arts.count(a) > 1))
    if dup:
        raise ValueError("two writers on one artifact refused: %s" % ", ".join(dup))
    children = [{k: v for k, v in ch.items() if k not in ("proof_mode", "proof_approved")} for ch in children]  # only the owner picks it
    for i, ch in enumerate(children, 1):
        gaps = contract_gaps(ch, allow_no_proof=bool(closeout_proof))
        if gaps:
            raise ValueError("child %d contract incomplete, missing: %s" % (i, ", ".join(gaps)))
    coord = role_profile("coordinator")
    goal = spec.get("goal") or spec.get("title") or "crew plan"
    pbody = ("Role: coordinator\nCoordinator: %s\n\nGOAL: %s\n\nDone when: %s\n\n"
             "Parent contract card. Children run in parallel%s, one writer each, each verified by %s.\n"
             % (current_profile(), goal, spec.get("done_when") or "every child card is done with a PASS verdict",
                " unless one runs after an earlier one" if any(order) else "", profile_prefix() + "verifier"))
    parent = create_card(spec.get("title") or goal, pbody, coord, initial_status="blocked", dry_run=dry_run)
    made = []
    for ch, after in zip(children, order):
        deps = [made[j - 1].get("id") or "CHILD%d" % j for j in after]
        if deps:
            ch["builds_on"] = ", ".join(deps)
        made.append(open_card(ch, dry_run=dry_run, parents=[parent.get("id") or "PARENT"] + deps,
                              allow_no_proof=bool(closeout_proof)))
    close_parents = [m.get("id") or "CHILD" for m in made]
    check = "%s %s closeout --cards %s" % (PYTHON, SELF, ",".join(close_parents))
    cproof = "%s && (%s)" % (check, closeout_proof) if closeout_proof else check
    # a split card's proof that runs a `.crew/` script is the verifier's like any such proof (coerce_verify): the
    # close-out card is `Verify: independent`, its run hands it to the verifier, who writes and runs the script
    independent = coerce_verify("proof", closeout_proof) == "independent"
    finish = ("Do not run the proof yourself: its script is written by the verifier, not by you. kanban_request_review("
              "summary=\"every child card is done\", reviewer=\"%s\"). Never kanban_complete this card yourself."
              % role_profile("verifier") if independent else
              "The coordinator loop runs this proof and closes this card itself once every child card is done; no "
              "session is started for it. A session that reaches it anyway (the owner unblocked it): call "
              "crew_verdict(card=$HERMES_KANBAN_TASK) (it runs the proof command and records the "
              "verdict). Verdict PASS: kanban_complete with its output. Otherwise kanban_block with kind 'transient' "
              "and the output.")
    cbody = ("Role: coordinator\nCoordinator: %s\n%s\nGOAL: close out %s\n\n%s"
             "Done when: every child card is done and %s.\n\n"
             "proof command: %s\n\n%s\n"
             % (current_profile(), "" if independent else "Close-out: %s\n" % CLOSEOUT_MECHANICAL,
                parent.get("id") or "PARENT", "Verify: independent\n\n" if independent else "",
                "the split card's own proof exits 0" if closeout_proof else "its latest verdict line is PASS",
                cproof, finish))
    closeout = create_card("close-out: " + (spec.get("title") or goal), cbody, coord,
                           parents=close_parents, initial_status=None if independent else "blocked", dry_run=dry_run)
    if closeout.get("id") and not dry_run:
        # code-authored (crew's closeout check, plus for a split the split card's owner-confirmed proof), so it is
        # its own snapshot; no origin or session in it, so the card still inherits its chat
        _append_card_event(closeout["id"], "proof_confirm", {"proof_cmd": cproof, "by": "crew",
                                                             "note": "close-out", "ts": time.time()})
    released = None
    if not dry_run:
        r = _kanban(["complete", parent["id"], "--summary",
                     "contract accepted; %d child card(s) released" % len(made)])
        released = r.returncode == 0
        if not released:
            raise RuntimeError("could not release parent %s: %s" % (parent["id"], (r.stderr or r.stdout)[-300:]))
    return {"parent": parent, "children": made, "closeout": closeout, "parent_released": released}


# ------------------------------------------------------------------ verdicts


def verdict_path(card_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(card_id))
    return os.path.join(hermes_home(), "crew", "verdicts", safe + ".jsonl")


def all_verdicts(card_id):
    """Every verdict line of a card, oldest first, from the base home and each profile home: the ONE reader.

    The verdict log is the only verdict record; the graph, the guard, the coordinator and the close rule
    all read it through here. A line copied into two homes (a symlinked dir) counts once; `ts` is a float
    and `rc` an int; `_home` and `_file` say where the line was found."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(card_id))
    homes = [base_home()]
    pd = os.path.join(base_home(), "profiles")
    if os.path.isdir(pd):
        homes += [os.path.join(pd, n) for n in sorted(os.listdir(pd))]
    out, seen = [], set()
    for h in homes:
        p = os.path.join(h, "crew", "verdicts", safe + ".jsonl")
        try:
            real = os.path.realpath(p)
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        v = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(v, dict):
                        continue
                    try:
                        v["ts"] = float(v.get("ts"))
                    except (TypeError, ValueError):
                        v["ts"] = 0.0
                    try:
                        v["rc"] = int(v.get("rc"))
                    except (TypeError, ValueError):
                        pass
                    key = (v["ts"], v.get("command"), v.get("rc"), v.get("verdict"))
                    if key in seen:
                        continue
                    seen.add(key)
                    v["_home"], v["_file"] = h, real
                    out.append(v)
        except OSError:
            continue
    out.sort(key=lambda v: v.get("ts") or 0)
    return out


def verdict_by(v):
    """The profile that ran a verdict line: `by`, or `profile` on a line written before `by` existed."""
    return str(v.get("by") or v.get("profile") or "")


def verdict_excerpt(v, limit=600):
    """The part of a verdict line's output that explains it, whitespace folded: a FAIL shows its end (where test
    runners print the failure summary), a PASS its start."""
    if v.get("verdict") == "FAIL":
        text = str(v.get("output_tail") or v.get("output_head") or "")
        return " ".join(text.split())[-limit:]
    return " ".join(str(v.get("output_head") or "").split())[:limit]


def kanban_run_id():
    """The dispatcher's run id for this process (the kernel pins HERMES_KANBAN_RUN_ID), or None."""
    raw = (os.environ.get("HERMES_KANBAN_RUN_ID") or "").strip()
    return int(raw) if raw.isdigit() else None


def record_verdict(card_id, command, rc, output, duration, by=None, for_event=None):
    os.makedirs(os.path.dirname(verdict_path(card_id)), exist_ok=True)
    line = {
        "ts": time.time(),
        "card": card_id,
        "by": by or current_profile(),
        "run_id": kanban_run_id(),
        "command": command,
        "rc": rc,
        "verdict": "PASS" if rc == 0 else "FAIL",
        "output_head": (output or "")[:OUTPUT_KEEP],
        "duration_s": round(float(duration), 3),
    }
    if len(output or "") > OUTPUT_KEEP:
        # test runners print the failure summary last: keep the end too, for the retry hand-off and the coordinator
        line["output_tail"] = output[-OUTPUT_TAIL_KEEP:]
    if for_event is not None:  # the coordinator's audit of one `completed` event: one line per event id
        line["for_event"] = int(for_event)
    with open(verdict_path(card_id), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line


# ------------------------------------------------------------------ the close rule
# One rule for closing a crew card, used by the plugin's kanban_complete guard (every profile) and by the
# coordinator loop's audit of a completion that got around it: the card's latest run of its proof command
# is a PASS, recorded after the newest claim, by a crew profile, with no FAIL line after it.


def needs_pass(body):
    """Does closing this card need a PASS line? Every crew card does except the plan's parent contract card:
    a coordinator card with no proof command is released by the plan itself, it is not work to verify."""
    if not is_crew_body(body):
        return False
    if verify_mode(body) == CLOSEOUT_MODE and not proof_cmd(body):
        return False        # a split child: the close-out card's proof is what closes the tree
    role = (field(body, "Role") or "").strip().lower()
    return not (role == "coordinator" and not proof_cmd(body))


SNAPSHOT_KINDS = ("origin", "proof_confirm", "proof_script_hash")
OWNER_BY = "owner"    # a proof_confirm written by the owner's /crew-proof answer: the only consent the snapshot trusts


def snapshot_events(card_id, db=None):
    """The card's snapshot events, oldest first, as (kind, payload) pairs: the `origin` written when it opened and any
    `proof_confirm` added since (the owner's /crew-proof answer, or the plan's own close-out card). A separate kind,
    not a second `origin`: origin events are the chat/session record (origin_of, crew_notify) and stay as written.
    `proof_script_hash` rides here too (the scripts a proof ran, see proof_script_hashes). `db` reads another board."""
    db = db or kanban_db()
    if not db:
        return []
    marks = ",".join("?" * len(SNAPSHOT_KINDS))
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            rows = conn.execute("select kind, payload from task_events where task_id = ? and kind in (%s) order by id"
                                % marks, (card_id,) + SNAPSHOT_KINDS).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    out = []
    for kind, payload in rows:
        try:
            data = json.loads(payload or "{}")
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append((kind, data))
    return out


def _snapshot_trusts(kind, data):
    """May a snapshot event's `proof_cmd` be the card's snapshot? `origin` (the intake at open), the owner's
    /crew-proof answer, or crew code carrying an already-owner-confirmed command (the plan's close-out card)."""
    return kind == "origin" or (kind == "proof_confirm" and
                                (data.get("by") == OWNER_BY
                                 or (data.get("by") == "crew" and data.get("note") == "close-out")))


def _consent_trusts(kind, data):
    """May a snapshot event carry the owner's consent (`proof_mode` / `approved_flagged`)? Only `origin` (the
    intake, itself gated so a flagged command records no consent) or the owner's /crew-proof answer. A
    proof_confirm written by anything else - a raw sqlite insert, the plan's close-out carry - is never consent."""
    return kind == "origin" or (kind == "proof_confirm" and data.get("by") == OWNER_BY)


def proof_snapshot(card_id, db=None):
    """The proof command this card was opened with (or the owner confirmed since), or None for a card that has
    no snapshot (opened before snapshots existed).

    This is the ONLY command a proof ever runs. The `proof command:` line on the card is model-authored text that
    anyone can edit, and a coordinator `rescope` is a model's proposal: neither can change what runs. A new
    command becomes the snapshot only through the owner's answer (a `proof_confirm` event)."""
    snap = None
    for kind, data in snapshot_events(card_id, db):
        if "proof_cmd" in data and _snapshot_trusts(kind, data):
            snap = str(data["proof_cmd"] or "").strip()
    return snap


def proof_snapshot_mode(card_id):
    """The per-card safety mode the owner chose ("safe", "brave"), newest first, or ''."""
    for kind, data in reversed(snapshot_events(card_id)):
        if data.get("proof_mode") in PROOF_MODES and _consent_trusts(kind, data):
            return data["proof_mode"]
    return ""


def proof_snapshot_approved(card_id):
    """Hashes of the flagged commands the owner approved for this card (see crew_safety.cmd_hash)."""
    return {d["approved_flagged"] for kind, d in snapshot_events(card_id)
            if d.get("approved_flagged") and _consent_trusts(kind, d)}


def close_proof_command(card_id, db=None):
    """The proof command a PASS line has to have run: the card's snapshot, '' when it has none. No body-line
    fallback: a card without an owner-confirmed command has no proof to run (spec step 6)."""
    return proof_snapshot(card_id, db) or ""


def proof_script_hashes(card_id):
    """{absolute path: sha256} of the proof scripts this card's proof has run, newest record per path.

    The snapshot binds the proof COMMAND string, but `python3 /x/.crew/verify.py` is only as good as the file
    behind it: on 2026-10-03 a worker rewrote verify.py to make its own proof pass (t_d3c396cd's audit follow-up).
    crew_safety.run_proof records each script's hash the first time it runs (a `proof_script_hash` event: at
    intake the script does not exist yet; the verifier writes it) and refuses a changed one. This guards against a
    writer grading its own homework, not against the coordinator: its `revise_script` decision records the new hash
    with its reason, or has the verifier rewrite the script (authorize_script_revision, send_to_verifier). The owner
    is never asked."""
    out = {}
    for kind, data in snapshot_events(card_id):
        if isinstance(data.get("script_hashes"), dict):
            out.update(data["script_hashes"])
    return out


def record_script_hashes(card_id, hashes, by="crew", why="", authorized_by=None):
    """Append the scripts' hashes to the card's snapshot (a no-op for an empty set); `why` is the reason of a
    revision and `authorized_by` the id of the coordinator decision that allowed it."""
    if not hashes:
        return False
    payload = {"script_hashes": dict(hashes), "by": by, "why": why, "ts": time.time()}
    if authorized_by is not None:
        payload["authorized_by"] = authorized_by
    return _append_card_event(card_id, "proof_script_hash", payload)


def authorize_script_revision(card_id, why):
    """The coordinator's permission for this card's verifier to rewrite the proof script once: an event written by
    crew code from a coordinator decision (never a body line a model could type). Consumed by the next run that
    records the changed hash (crew_safety.script_change)."""
    return _append_card_event(card_id, "proof_script_hash", {"authorizes": why, "by": "coordinator",
                                                              "ts": time.time()})


def decision_id(card_id, kind, db=None):
    """The event id of the card's newest `crew_decision` of this kind, None when there is none."""
    db = db or kanban_db()
    if not db:
        return None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            row = conn.execute("select max(id) from task_events where task_id = ? and kind = 'crew_decision' "
                               "and json_extract(payload, '$.decision') = ?", (card_id, kind)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    return row[0] if row else None


def lift_into_review(card_id, reviewer, summary):
    """A stopped card into the kernel's `review` for `reviewer` with no gap a dispatcher could claim it in: the
    kernel calls run back to back in this process (no `hermes` subprocess between them), and a card the dispatcher
    claimed in between still goes (request_review refuses only a claim whose worker process is alive; a bare claim
    has no run to protect). Returns (ok, reason)."""
    kb, conn = kb_conn()
    try:
        task = kb.get_task(conn, card_id)
        if task is None:
            return False, "no such card"
        if task.status == "triage":
            kb.specify_triage_task(conn, card_id, author=current_profile())
        elif task.status == "blocked":
            kb.unblock_task(conn, card_id)
        ok, why = kb.request_review(conn, card_id, summary=summary, reviewer=reviewer, with_reason=True)
        if not ok:
            task = kb.get_task(conn, card_id)
            if task.status == "review" and task.assignee == reviewer:     # the kernel's own unblock resumed it there
                return True, reviewer
        return ok, why or reviewer
    finally:
        conn.close()


def send_to_verifier(card_id, summary):
    """Hand a card to its verifier's review step without a writer run: the card's model pin is swapped for the
    router's `review` pick (repin_for_review, as for any `Verify: independent` card), then the card goes into `review`
    with the verifier as reviewer (lift_into_review). A stopped card is lifted by that same step, never before it:
    the pin is swapped while the card cannot be claimed. Returns {"ok", "why"}."""
    row = card_row(card_id)
    if not row:
        return {"ok": False, "why": "no such card"}
    if verify_mode(row[4]) != "independent":
        return {"ok": False, "why": "not an independent-verification card"}
    repin_for_review(card_id)
    ok, why = lift_into_review(card_id, role_profile("verifier"), summary[:400])
    return {"ok": ok, "why": str(why)[-200:]}


def pending_script_authorization(card_id):
    """The reason of an authorization no later hash record has used up, else ''."""
    why = ""
    for kind, data in snapshot_events(card_id):
        if data.get("authorizes"):
            why = str(data["authorizes"])
        elif isinstance(data.get("script_hashes"), dict):
            why = ""
    return why


def script_revisions(card_id, db=None):
    """The reasons proof scripts of this card were revised, oldest first (a revision record carries a `why`)."""
    return [str(d["why"]) for kind, d in snapshot_events(card_id, db) if d.get("why") and d.get("script_hashes")]


def carry_script_hashes(src_card, dst_card):
    """An audit follow-up starts with its parent's hashes (and any authorization the coordinator gave the parent),
    so it cannot rewrite the script it was opened to fix unless the coordinator allowed it."""
    done = record_script_hashes(dst_card, proof_script_hashes(src_card), by="carried from %s" % src_card)
    why = pending_script_authorization(src_card)
    if why:
        authorize_script_revision(dst_card, why)
    return done


def closer_profiles(body=""):
    """The profiles whose verdict line counts toward closing this card. `Verify: proof`: the writer's profile;
    `Verify: independent`: the verifier's. The coordinator's own run counts in both (its `verify` decision and its
    audit are a second run of the proof, by nobody who wrote the card). A card with no `Verify:` line (opened
    before it existed) keeps the old rule: every crew role."""
    coord = {profile_prefix() + "coordinator", role_profile("coordinator"), OWNER_BY}
    mode = verify_mode(body)
    if mode == "independent":
        return {profile_prefix() + "verifier", role_profile("verifier")} | coord
    if mode == "proof":
        role = (field(body, "Role") or "").strip().lower()
        crew_writers = writer_roles()
        writers = [role] if role in crew_writers else list(crew_writers)
        return {profile_prefix() + r for r in writers} | {role_profile(r) for r in writers} | coord
    roles = all_roles()
    return {profile_prefix() + r for r in roles} | {role_profile(r) for r in roles}


def claimed_at(card_id, before_event_id=None):
    """Epoch seconds of the card's newest `claimed` event (before `before_event_id` when given), or None."""
    db = kanban_db()
    if not db:
        return None
    sql, args = "select max(created_at) from task_events where task_id = ? and kind = 'claimed'", [card_id]
    if before_event_id is not None:
        sql, args = sql + " and id < ?", args + [int(before_event_id)]
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            row = conn.execute(sql, args).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    return row[0] if row and row[0] is not None else None


def verdict_lines(card_id, claimed_ts=None, verdicts=None):
    """The card's PASS/FAIL lines, oldest first, since its newest claim when `claimed_ts` is given (a line from
    before the run that is finishing now proves nothing about that run)."""
    vs = [v for v in (all_verdicts(card_id) if verdicts is None else verdicts) if v.get("verdict") in ("PASS", "FAIL")]
    if claimed_ts is not None:
        vs = [v for v in vs if (v.get("ts") or 0) >= claimed_ts]
    return vs


def judge_verdicts(card_id):
    """The card's PASS/FAIL lines run by someone who did not write it - the verifier or the coordinator (its
    verify decision and its audit). "Passed first try" is about these: the writer's own PASS proves nothing
    independent (2026-10-03, t_d3c396cd: the worker's PASS, then the coordinator's audit FAIL, showed as
    "passed first try")."""
    judges = {profile_prefix() + r for r in ("verifier", "coordinator")} | \
        {role_profile(r) for r in ("verifier", "coordinator")} | {OWNER_BY}
    return [v for v in verdict_lines(card_id) if v.get("by") in judges]


def first_pass(card_id):
    """{passes, fails, first_pass, rounds} over the judge lines, or {} when no judge has run the proof yet."""
    lines = judge_verdicts(card_id)
    if not lines:
        return {}
    fails = 0
    for rec in lines:
        if rec["verdict"] == "PASS":
            return {"passes": sum(1 for v in lines if v["verdict"] == "PASS"),
                    "fails": fails, "first_pass": fails == 0, "rounds": len(lines)}
        fails += 1
    return {"passes": 0, "fails": fails, "first_pass": False, "rounds": len(lines)}


def close_check(card_id, body, claimed_ts=None, verdicts=None):
    """(ok, reason): may this card be closed now? `reason` is the exact thing missing when it may not.

    The rule: the newest run of the card's proof command is a PASS, recorded since the newest claim by a crew
    profile, and the newest verdict line of any kind is a PASS too (a check that failed after the proof passed
    holds the card). `claimed_ts` is the newest claim's time (None: never claimed, no age limit). The dashboard's
    verdict chip shows `verdict_lines(...)[-1]`, the same line this rule ends on."""
    if not needs_pass(body):
        return True, "no proof to run on this card"
    cmd = close_proof_command(card_id)
    if not cmd:
        return False, ("the card has no owner-confirmed proof command, so no PASS line can exist for it. Block it "
                       "and let the owner close it (hermes kanban complete) or name a proof")
    vs = verdict_lines(card_id, claimed_ts, verdicts)
    proof = [v for v in vs if (v.get("command") or "") == cmd]
    if not proof:
        return False, ("no verdict line for the card's proof command `%s` since the newest claim; call "
                       "crew_verdict(card=%s)" % (cmd[:120], card_id))
    if proof[-1]["verdict"] != "PASS":
        return False, "the newest run of the proof command `%s` is a FAIL (rc=%s)" % (cmd[:120], proof[-1].get("rc"))
    if vs[-1]["verdict"] != "PASS":
        return False, "a check failed after the PASS line: `%s` (rc=%s)" % (
            (vs[-1].get("command") or "")[:120], vs[-1].get("rc"))
    closers = closer_profiles(body)
    if verdict_by(proof[-1]) not in closers:
        mode = verify_mode(body)
        who = {"proof": "the writer", "independent": "the verifier (kanban_request_review, reviewer %sverifier)"
               % profile_prefix()}.get(mode, "a crew role profile")
        return False, "the PASS line was run by %r, not by %s" % (verdict_by(proof[-1]) or "unknown", who)
    return True, "PASS by %s" % verdict_by(proof[-1])


FIX_DECISIONS = ("retry", "rescope", "split", "revise_script")      # the coordinator decisions that start a card over


def rework_fails(card_id):
    """FAIL lines since the card was last started over. Two end a rework loop; a coordinator fix (a `retry`,
    `rescope` or `split` decision) is a new start, so the count begins again after the newest one."""
    reset = None
    db = kanban_db()
    if db:
        marks = ",".join("?" * len(FIX_DECISIONS))
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            try:
                row = conn.execute("select max(created_at) from task_events where task_id = ? and "
                                   "kind = 'crew_decision' and json_extract(payload, '$.decision') in (%s)"
                                   % marks, (card_id,) + FIX_DECISIONS).fetchone()
            finally:
                conn.close()
            reset = row[0] if row else None
        except Exception:
            reset = None
    return sum(1 for v in all_verdicts(card_id)
               if v.get("verdict") == "FAIL" and (reset is None or (v.get("ts") or 0) > reset))


PROOF_BLOCKED = 5       # `verdict` exit code: the safety floor refused the proof, nothing ran, no verdict line


def run_verdict(card, by=None, timeout=300, no_hand_back=False, for_event=None):
    """Run the card's owner-confirmed proof and record the verdict line: the one implementation behind the
    `verdict` CLI subcommand and the crew_verdict tool. Returns a dict: `rc` (the CLI exit code: 0 PASS, 1 FAIL,
    3 second FAIL, 5 blocked, 2 no such card), `text` (the lines the CLI prints, the result word first) and the
    structured fields the tool reports (`verdict`, `fails`, `handed_back`, `blocked`, `proof_command`, `output`,
    `proof_rc`, `file`, `error`). The default timeout is the CLI's, so both entry points give a slow proof the same time."""
    row = card_row(card)
    if not row:
        return {"rc": 2, "text": "error: no such card %s" % card, "error": "no such card %s" % card}
    cmd = close_proof_command(card)
    notes = []
    if proof_cmd(row[4]) and proof_cmd(row[4]) != cmd:
        notes.append("note: the proof command line on the card (%s) is not the one the card opened with; it is "
                     "ignored" % proof_cmd(row[4])[:80])
    res = {"proof_command": cmd, "file": verdict_path(card), "proof_rc": 1}
    if not cmd:
        body = ["card %s has no owner-confirmed proof command; FAIL until the owner confirms one" % card]
        rec = record_verdict(card, "", 1, "no owner-confirmed proof command on the card", 0, by=by,
                             for_event=for_event)
        shown = ""
    else:
        t0 = time.time()
        run = crew_safety.run_proof(cmd, None, timeout, crew_safety.proof_mode(card, cmd), card=card)
        if run.blocked:
            res.update(rc=PROOF_BLOCKED, verdict="BLOCKED", blocked=run.blocked)
            res["text"] = "\n".join(["verdict: BLOCKED - %s" % run.blocked] + notes + [
                "proof command: %s" % cmd,
                "proof BLOCKED by Hermes safety, not run: %s" % run.blocked])
            return res
        rec = record_verdict(card, cmd, run.rc, run.out, time.time() - t0, by=by, for_event=for_event)
        shown = run.out.rstrip()[:OUTPUT_KEEP]
        res["proof_rc"] = run.rc
        body = ["proof command: %s" % cmd, "rc=%d" % run.rc, "raw output:", shown or "(no output)"]
    if by and by in {profile_prefix() + "verifier", role_profile("verifier")}:
        # the verifier's session is running, so its skills are loaded: the card's list goes back to the writer's
        # before a request-changes (here, or the verifier's own) can hand the card to a writer run
        try:
            skills_for_writer(card)
        except Exception:  # noqa: BLE001 - never fail a verdict over the skill list
            pass
    fails = rework_fails(card)
    res.update(verdict=rec["verdict"], fails=fails, output=shown)
    tail = []
    if rec["verdict"] == "PASS":
        head, code = "verdict: PASS", 0
    elif fails >= 2:
        reason = ("crew: %d failed verifications on this card. %s" % (
            fails, (rec.get("output_head") or "").strip().splitlines()[0][:180] if rec.get("output_head") else ""))
        how = "not handed back (--no-hand-back)" if no_hand_back else hand_back(card, reason)
        res["handed_back"] = how
        head, code = "verdict: FAIL, handed back - %s" % how, 3
        tail = ["second FAIL: the rework loop is closed - %s" % how]
    else:
        head, code = "verdict: FAIL (fails on this card: %d)" % fails, 1
    res["rc"] = code
    res["text"] = "\n".join([head] + notes + body + tail + ["fails on this card: %d  file: %s" % (fails, verdict_path(card))])
    return res


def cmd_verdict(args):
    given = (args.command or "").strip()
    if given and card_row(args.card):
        cmd = close_proof_command(args.card)
        if given != cmd:
            print("refused: `verdict` runs only the card's owner-confirmed proof command%s. A different command "
                  "is not run: the verifier runs its extra check with its own terminal tool."
                  % ((" (%s)" % cmd[:80]) if cmd else ""))
            return 4
    res = run_verdict(args.card, by=args.by, timeout=args.timeout, no_hand_back=args.no_hand_back,
                      for_event=getattr(args, "for_event", None))
    print(res["text"])
    return res["rc"]


def hand_back(card_id, reason):
    """Two failed verifications end the rework loop, and the owner is not asked: the coordinator decides.

    A verifier's review run goes back to its writer through the kernel's request-changes. Any other run (the
    writer proving its own card, a coordinator audit) has no review to return, so the card blocks as
    `transient`; the coordinator loop handles both on the next tick and its decision turn is handed the FAIL
    lines. Returns one line saying which happened."""
    res = _kanban(["request-changes", card_id, reason], timeout=120)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    if res.returncode == 0:
        return "returned to its writer (request-changes): %s" % (out.splitlines()[-1] if out else "ok")
    res = _kanban(["block", card_id, "--kind", "transient", reason], timeout=120)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    return "blocked as transient for the coordinator (rc=%d): %s" % (res.returncode,
                                                                    out.splitlines()[-1] if out else "no output")


def progress_path(card_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(card_id))
    return os.path.join(hermes_home(), "crew", "progress", safe + ".json")


def load_progress(card_id):
    try:
        with open(progress_path(card_id), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def start_progress(card_id, units):
    """One entry per unit of work, so the verifier can see which units passed.

    A single proof command says the card is done or not; a card with several deliverables needs
    per-unit evidence (the feature_list.json pattern from the round-2 research).
    """
    units = [u.strip() for u in units if u and u.strip()]
    if not units:
        return None
    data = {"card": card_id, "units": [{"unit": u, "pass": None, "evidence": "", "by": ""}
                                       for u in units],
            "created_at": time.time(), "updated_at": time.time()}
    os.makedirs(os.path.dirname(progress_path(card_id)), exist_ok=True)
    with open(progress_path(card_id), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    return progress_path(card_id)


def record_progress(card, unit=None, result=None, evidence=None, by="writer"):
    """List a card's units (no `unit`), or mark one: the one implementation behind the `progress` CLI subcommand
    and the crew_progress tool. `result` is True (pass), False (fail) or None (leave as is). Returns a dict:
    `text` (the lines the CLI prints) plus `card`, `unit`, `result` (PASS/FAIL/open), `by`, `passed`, `total`
    and `units`."""
    data = load_progress(card)
    if not data:
        data = {"card": card, "units": [], "created_at": time.time()}

    def mark(u):
        return "PASS" if u.get("pass") is True else ("FAIL" if u.get("pass") is False else "open")

    if not unit:
        units = data.get("units") or []
        passed = sum(1 for u in units if u.get("pass") is True)
        lines = ["card %s - %d of %d units passed" % (card, passed, len(units))]
        for u in units:
            lines.append("  [%s] %s%s" % (mark(u), u.get("unit"), (" - " + u.get("evidence", "")) if u.get("evidence") else ""))
        return {"text": "\n".join(lines), "card": card, "unit": None, "result": None, "by": None,
                "passed": passed, "total": len(units), "units": units}
    hit = None
    for u in data["units"]:
        if u.get("unit") == unit:
            hit = u
            break
    if hit is None:
        hit = {"unit": unit, "pass": None, "evidence": "", "by": ""}
        data["units"].append(hit)
    if result is not None:
        hit["pass"] = result
    if evidence is not None:
        hit["evidence"] = evidence
    hit["by"] = by
    data["updated_at"] = time.time()
    os.makedirs(os.path.dirname(progress_path(card)), exist_ok=True)
    with open(progress_path(card), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    passed = sum(1 for u in data["units"] if u.get("pass") is True)
    return {"text": "card %s - unit %r: %s by %s (%d of %d units passed)" % (
                card, unit, mark(hit), by, passed, len(data["units"])),
            "card": card, "unit": unit, "result": mark(hit), "by": by, "passed": passed,
            "total": len(data["units"]), "units": data["units"]}


def cmd_progress(args):
    print(record_progress(args.card, args.unit, args.pass_, args.evidence, args.by)["text"])
    return 0


def closeout_stand_ins(card_id, db=None):
    """The cards that carry this card's work on in a close-out check, [] when none: a review the coordinator answered
    with a rework card (its applied `rework` decision: the rework and the new review card), or a done card whose audit
    failed (its `audit` decision's follow-up card). Read from the card's crew_decision events, newest first."""
    db = db or kanban_db()
    if not db:
        return []
    for (payload,) in q_db(db, "select payload from task_events where task_id = ? and kind = 'crew_decision' "
                               "order by id desc", (card_id,)):
        try:
            d = json.loads(payload or "{}")
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("decision") == "rework" and d.get("applied") and d.get("review_card"):
            return [x for x in (d.get("rework_card"), d["review_card"]) if x]
        if d.get("decision") == "audit":
            if d.get("outcome") in ("fail", "blocked") and d.get("followup"):
                return [d["followup"]]
            if d.get("outcome") == "pass":
                return []
    return []


def closeout_card_ok(card_id, lines, depth=0):
    """One card of a close-out check, its line appended to `lines`: done with a PASS as its latest verdict (or a split
    child with no proof of its own); a card whose work went on to stand-in cards (closeout_stand_ins) is done when it
    is done and every stand-in passes this check in turn."""
    row = card_row(card_id)
    vs = all_verdicts(card_id)
    last = vs[-1]["verdict"] if vs else "none"
    status = row[2] if row else "missing"
    stand = closeout_stand_ins(card_id) if status == "done" and depth < 8 else []
    lines.append("%s status=%s latest_verdict=%s%s" % (card_id, status, last,
                                                         (" carried on by %s" % ",".join(stand)) if stand else ""))
    if stand:
        return all([closeout_card_ok(s, lines, depth + 1) for s in stand])
    unproven = last == "none" and row and not needs_pass(row[4])     # a split child: the close-out proof counts
    return status == "done" and (last == "PASS" or bool(unproven))


def closeout_waiting(db, card_id, status=None, body=None):
    """A mechanical close-out the coordinator loop is waiting with (its newest crew_decision is `closeout_wait`, it is
    blocked and not stopped by the owner): the ids of its parents that are still open ([] when they all just ended and
    the loop has not run the proof yet). None for any other card: only then is its block the owner's business."""
    if status is None or body is None:
        rows = q_db(db, "select status, body from tasks where id = ?", (card_id,))
        if not rows:
            return None
        status, body = rows[0]
    if status != "blocked" or not mechanical_closeout(body):
        return None
    dec = q_db(db, "select payload from task_events where task_id = ? and kind = 'crew_decision' "
                   "order by id desc limit 1", (card_id,))
    try:
        newest = json.loads(dec[0][0] or "{}").get("decision") if dec else ""
    except (ValueError, AttributeError):
        newest = ""
    if newest != "closeout_wait" or parked_by_owner(db, card_id):
        return None
    return [r[0] for r in q_db(db, "select t.id, t.status from task_links l join tasks t on t.id = l.parent_id "
                                   "where l.child_id = ? order by t.id", (card_id,))
            if r[1] not in ("done", "archived")]


def cmd_closeout(args):
    lines = []
    ok = all([closeout_card_ok(cid, lines) for cid in args.cards.split(",") if cid])
    for line in lines:
        print(line)
    return 0 if ok else 1


def rewrite_line(body, label, value):
    """Replace the `Label: ...` line, or append it: one owner for editing a contract line."""
    line = "%s: %s" % (label, " ".join(str(value).split()))
    new, hits = re.subn(r"(?mi)^\s*%s:.*$" % re.escape(label), lambda _m: line, body or "", count=1)
    return new if hits else (body or "").rstrip() + "\n" + line + "\n"


def pending_proof_ask(card_id, board=None):
    """The proof question the owner has not answered, or None: the newest `ask_owner` decision that carries a
    `proof_ask` ({kind: "rescope", proposed} or {kind: "blocked", command, reason}), unless a `proof_confirm`
    written by the owner came after it. The coordinator writes it (crew_coordinator.ask_proof),
    the owner's /crew-proof answer closes it. Read on the board the card lives on."""
    board = board or card_home_board(card_id)
    db = kanban_db(board) if board else kanban_db()
    return proof_ask_in(db, card_id) if db else None


def proof_ask_in(db, card_id):
    """pending_proof_ask read straight from the board file `db`."""
    rows = q_db(db, "select kind, payload from task_events where task_id = ? and kind in "
                    "('crew_decision', 'proof_confirm') order by id", (card_id,))
    ask = None
    for kind, payload in rows:
        try:
            data = json.loads(payload or "{}")
        except ValueError:
            continue
        if kind == "proof_confirm" and isinstance(data, dict) and data.get("by") == OWNER_BY:
            ask = None
        elif isinstance(data, dict) and data.get("decision") == "ask_owner" and isinstance(data.get("proof_ask"), dict):
            ask = data["proof_ask"]
    return ask


OWNER_WAIT_KINDS = ("crew_decision", "proof_confirm", "blocked", "block_loop_detected", "gave_up", "scheduled",
                    "unblocked", "specified", "claimed", "completed")


def owner_wait(db, card_id):
    """What the card waits on from the owner, read from its events on the board file `db`: {"ask", "held"}.

    `ask` is the open coordinator question: an ask_owner decision newer than the last block that is not a
    /crew-stop park, with no unblock, claim, triage exit or other decision after it; a proof question the owner has
    not answered counts too. `held` is the reason of the block the card was in when nothing has moved it since
    (a /crew-stop park on top of it keeps it): a parked card with a `held` was blocked before the owner stopped it,
    and resuming it would skip that block. Both '' when the card waits on nothing."""
    out = {"ask": "", "held": ""}
    rows = q_db(db, "select kind, payload from task_events where task_id = ? and kind in (%s) order by id"
                % ",".join("?" * len(OWNER_WAIT_KINDS)), (card_id,) + OWNER_WAIT_KINDS)
    for kind, payload in rows:
        try:
            data = json.loads(payload or "{}")
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        reason = " ".join(str(data.get("reason") or "").split())
        if kind == "crew_decision":
            out["ask"] = (str(data.get("question") or "").strip() or "the coordinator asked you"
                          if data.get("decision") == "ask_owner" else "")
        elif kind == "proof_confirm":
            out["ask"] = "" if data.get("by") == OWNER_BY else out["ask"]
        elif kind in ("blocked", "scheduled") and reason.startswith((OWNER_STOP_MARK, OWNER_TAKE_MARK) + USAGE_PARK_MARKS):
            continue
        elif kind == "scheduled" and not reason:
            continue
        elif kind in ("blocked", "block_loop_detected", "gave_up"):
            out = {"ask": "", "held": reason or kind}
        elif kind in ("unblocked", "specified", "claimed", "completed", "scheduled"):
            out = {"ask": "", "held": ""}
    proof = proof_ask_in(db, card_id)
    if proof and not out["ask"]:
        out["ask"] = "proof question: %s" % (proof.get("proposed") or proof.get("command") or proof.get("kind"))
    return out


def owner_proof_answer(card_id, brave=False, board=None):
    """The owner's answer to the coordinator's proof question, through /crew-proof: the ONE way a proof command
    other than the opening one, or a flagged one, ever runs. Refused inside any agent run (a worker, the verifier,
    the coordinator's turn): only the owner's own /crew-proof answer counts, never the model whose proposal it is.
    Every read and write goes to the board the card lives on."""
    if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("CREW_COORDINATOR_TURN"):
        return "refused: a proof question is answered by the owner (/crew-proof), not from inside a card's run"
    with on_board(board or card_home_board(card_id)):
        return _owner_proof_answer(card_id, brave)


def _owner_proof_answer(card_id, brave):
    ask = pending_proof_ask(card_id)
    if not ask:
        return "no open proof question on %s" % card_id
    if ask.get("kind") == "rescope":
        cmd = str(ask.get("proposed") or "").strip()
    elif brave:
        cmd = close_proof_command(card_id)
    else:
        return ("this proof was blocked by Hermes safety: answer `/crew-proof %s brave` to run it for this card, "
                "or ask the coordinator for a different proof" % card_id)
    if not cmd:
        return "nothing to confirm: the question carries no proof command"
    payload = {"proof_cmd": cmd, "by": OWNER_BY, "ts": time.time()}
    if brave:
        payload["proof_mode"] = "brave"
    _append_card_event(card_id, "proof_confirm", payload)
    row = card_row(card_id)
    if ask.get("kind") == "rescope" and row:
        _kanban(["edit", card_id, "--body", rewrite_line(row[4], "proof command", cmd)])
    res = lift_block(card_id)
    return ("confirmed proof for %s: %s%s; card %s" % (card_id, cmd[:120], " (brave)" if brave else "",
                                                       res.get("status") or "not blocked"))


def ledger_files(card_id):
    """Every budget ledger for this card, in this home and in every profile home."""
    base = base_home()
    roots = [os.path.join(base, "crew", "budget")]
    profdir = os.path.join(base, "profiles")
    if os.path.isdir(profdir):
        for name in sorted(os.listdir(profdir)):
            roots.append(os.path.join(profdir, name, "crew", "budget"))
    found = []
    for root in roots:
        path = os.path.join(root, card_id + ".json")
        if os.path.exists(path):
            found.append(path)
    return found


def spent_tokens(card_id):
    """Highest 'used' recorded for the card across all its ledgers."""
    used = 0
    for path in ledger_files(card_id):
        try:
            with open(path, encoding="utf-8") as fh:
                used = max(used, int(json.load(fh).get("used") or 0))
        except Exception:
            continue
    return used


def triage_exit(card_id, body=None, author=None):
    """triage -> todo (ready when no parent is open) through the kernel's own exit, `specify_triage_task`: one
    transaction that writes `body` when given (None leaves every field alone), moves the card and records a
    `specified` event plus an audit comment. The kernel's second same-kind block (BLOCK_RECURRENCE_LIMIT) is what
    sends a card to triage, and its block counter is left as it is. True when the card left triage."""
    kb, conn = kb_conn()
    try:
        return bool(kb.specify_triage_task(conn, card_id, body=body, author=author or current_profile()))
    finally:
        conn.close()


# The words /crew-stop and the usage governor write into the block (or the schedule) that parks a card. Everything
# that must leave such a card alone (coordinator, heal, notify) recognises the current lifecycle reason, so there is
# one reader. parked_by_usage distinguishes the governor's holds from an owner's stop when it is time to release them.
OWNER_STOP_MARK = "stopped by owner (/crew-stop)"
OWNER_TAKE_MARK = "taken by owner"
USAGE_HOLD_MARK = "usage-hold until "
USAGE_WARN_MARK = "usage-warn until "
USAGE_PARK_MARKS = (USAGE_HOLD_MARK, USAGE_WARN_MARK)


def owner_stop_reason(card_id):
    return "%s - continue with /crew-unstuck %s" % (OWNER_STOP_MARK, card_id)


def owner_take_reason(card_id):
    return "%s - finish with /crew-done %s, or /crew-resume %s to hand it back" % (OWNER_TAKE_MARK, card_id, card_id)


def taken_by_owner(db, card_id):
    return _parked_event(db, card_id, (OWNER_TAKE_MARK,))


def _parked_event(db, card_id, marks):
    """The newest parking event when its reason starts with one of `marks`, else None. Read-only and fail-closed."""
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            st = conn.execute("select status from tasks where id = ?", (card_id,)).fetchone()
            if not st or st[0] not in ("blocked", "scheduled"):
                return None
            ev = conn.execute("select id, kind, payload from task_events where task_id = ? and kind in "
                              "('blocked','scheduled','unblocked','block_loop_detected','gave_up') "
                              "order by id desc limit 1", (card_id,)).fetchone()
        finally:
            conn.close()
        if not ev or ev[1] not in ("blocked", "scheduled"):
            return None
        reason = str((json.loads(ev[2] or "{}") or {}).get("reason") or "")
        mark = next((word for word in marks if reason.startswith(word)), "")
        return {"event": ev[0], "reason": reason, "mark": mark} if mark else None
    except Exception:  # noqa: BLE001
        return None


def parked_by_owner(db, card_id):
    """The current park event id for /crew-stop OR a usage-governor hold, else 0.

    The legacy name is retained for callers: their shared rule is that coordinator, heal and notify leave a deliberate
    park alone. Automatic release must call parked_by_usage instead, so this broader predicate can never release an
    owner's stop or question. An unblock newer than the park makes both predicates false at once.
    """
    parked = _parked_event(db, card_id, (OWNER_STOP_MARK, OWNER_TAKE_MARK) + USAGE_PARK_MARKS)
    return parked["event"] if parked else 0


def parked_by_usage(db, card_id):
    """{event, reason, mark} only while the newest lifecycle event is the usage governor's own park, else None."""
    return _parked_event(db, card_id, USAGE_PARK_MARKS)


def usage_hold_text(db, card_id):
    """'held by the usage governor until <reset>' for a governor-held card, else ''."""
    held = parked_by_usage(db, card_id)
    if not held:
        return ""
    rest = held["reason"][len(held["mark"]):].strip()
    until = rest.split(" - ", 1)[0].strip() if rest else ""
    return "held by the usage governor until %s" % until if until else "held by the usage governor"


def _governor_hold_blocks_resume(db, card_id, assignee="", provider="", model=""):
    """True while the meter still parks this pool (or cannot be read): a governor hold is the
    governor's to release, never /crew-resume's or /crew-unstuck's, until the meter clears."""
    if not parked_by_usage(db, card_id):
        return False
    try:
        import crew_usage
        snap = crew_usage.shared_monitor().snapshot()
    except Exception:  # noqa: BLE001 - an unreadable meter keeps the hold rather than releasing it by hand
        return True
    if not snap.get("enabled"):
        return False
    if not snap.get("active"):
        return True
    return crew_usage.pool_parks(snap.get("level", ""), card_pool(assignee, provider, model))


def lift_block(card_id, profile=None, body=None):
    """Put a blocked or triaged card back in the queue. Returns {rc, out, status}.

    triage: `triage_exit`, with `body` (the coordinator's rewrite: the new approach) when given.
    blocked / scheduled (a card /crew-stop parked): `hermes kanban unblock`. Acted on through the card's board."""
    with on_board(card_home_board(card_id)):
        return _lift_block(card_id, profile, body)


def _lift_block(card_id, profile, body):
    row = card_row(card_id)
    if not row:
        return {"rc": 2, "out": "no such card", "status": None}
    if row[2] == "triage":
        try:
            ok = triage_exit(card_id, body=body)
            res = {"rc": 0 if ok else 1, "out": "left triage" if ok else "not in triage any more"}
        except (RuntimeError, ValueError) as exc:
            res = {"rc": 2, "out": str(exc)[:200]}
    elif row[2] in ("blocked", "scheduled"):
        cmd = [hermes_bin()] + (["-p", profile] if profile else []) + ["kanban"] + board_argv() + ["unblock", card_id]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace")
        except OSError as exc:      # no runnable hermes (Windows raises where POSIX returns 127): a failed call,
            res = {"rc": 127, "out": "hermes did not start: %s" % str(exc)[:160]}   # so callers take their fallback
        else:
            lines = (done.stdout + done.stderr).strip().splitlines()
            res = {"rc": done.returncode, "out": lines[-1] if lines else ""}
    else:
        res = {"rc": 0, "out": "already %s" % row[2]}
    res["status"] = (card_row(card_id) or [None] * 3)[2]
    return res


def verifier_block(card_id):
    """The verifier's finding when this card is blocked by the verifier's own run, else None.

    A `Verify: independent` card whose newest run is a verifier run that ended `blocked` is stopped by the
    verifier's judgement (t_3f619c1d: fabricated citations, a quality call a passing proof script cannot make).
    No proof result may lift it: it goes to the coordinator, who sends the fix to the writer, rescopes or asks the
    owner. Returns {"run", "reason"} (the reason is the `blocked` event the run wrote)."""
    db = kanban_db()
    if not db:
        return None
    row = card_row(card_id)
    if not row or row[2] != "blocked" or verify_mode(row[4]) != "independent":
        return None
    judges = {profile_prefix() + "verifier", role_profile("verifier")}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            run = conn.execute("select id, profile, outcome from task_runs where task_id = ? order by id desc limit 1",
                               (card_id,)).fetchone()
            if not run or run[1] not in judges or run[2] != "blocked":
                return None
            ev = conn.execute("select payload from task_events where task_id = ? and kind = 'blocked' "
                              "order by id desc limit 1", (card_id,)).fetchone()
        finally:
            conn.close()
        reason = str((json.loads(ev[0] or "{}") if ev else {}).get("reason") or "")
    except Exception:
        return None
    return {"run": run[0], "reason": reason}


def hand_to_writer(card_id):
    """After a coordinator retry lifted an `independent` card: the WRITER runs next, never the verifier again.

    The kernel resumes a card whose block came from a review run in `review` (unblock_task), i.e. straight back to
    the verifier with nothing changed (t_3f619c1d, run 8). `reopen_review_task` sends it to `ready` for the
    implementer; a card still assigned to the verifier (an implementer recorded wrongly) is given to the card's
    writer profile (its `Role:` line, else the first writer). Returns {"reopened", "assigned"}."""
    out = {"reopened": False, "assigned": ""}
    row = card_row(card_id)
    if not row or verify_mode(row[4]) != "independent":
        return out
    try:
        if skills_for_writer(card_id) is not None:      # a review swap left the verifier's skill on the card
            out["skills"] = "writer"
    except Exception:  # noqa: BLE001 - a skill list that could not be restored must not stop the hand-back
        pass
    judges = {profile_prefix() + "verifier", role_profile("verifier")}
    role = (field(row[4], "Role") or "").strip().lower()
    writer = role_profile(role if role in writer_roles() else default_writer())
    if row[2] != "review" and not (row[2] in ("ready", "todo") and row[3] in judges):
        return out                    # nothing to hand back: the writer is already next
    kb, conn = kb_conn()
    try:
        if row[2] == "review":
            out["reopened"] = bool(kb.reopen_review_task(conn, card_id))
        now = card_row(card_id) or row
        if now[2] in ("ready", "todo") and now[3] in judges and kb.assign_task(conn, card_id, writer):
            out["assigned"] = writer
    finally:
        conn.close()
    return out


def unstuck_card(card_id, dry_run=False):
    """The owner's way out when the coordinator has given up: (ok, text). A card in triage leaves it through the
    kernel's own exit with no field changed (it lands in todo, ready when no parent is open); a blocked card is
    unblocked with `hermes kanban unblock`; so is a card /crew-stop parked (blocked, or scheduled when it was
    parent-gated), which then resumes with its whole history. Any other state has nothing to unstick. The card is
    acted on through the board it lives on."""
    with on_board(card_home_board(card_id)):
        return _unstuck_card(card_id, dry_run)


def _unstuck_card(card_id, dry_run=False):
    row = card_row(card_id)
    if not row:
        return False, "no such card: %s" % card_id
    if not is_crew_body(row[4]):
        return False, "%s is not a crew card" % card_id
    db = kanban_db()
    if parked_by_usage(db, card_id):
        model, provider = card_pin(card_id)
        if _governor_hold_blocks_resume(db, card_id, row[3] or "", provider, model):
            return False, "%s is %s" % (card_id, usage_hold_text(db, card_id))
    parked = row[2] == "scheduled" and parked_by_owner(db, card_id)
    if row[2] not in ("triage", "blocked") and not parked:
        return False, "%s is %s: nothing to unstick" % (card_id, row[2])
    if dry_run:
        return True, "%s: %s -> would go back in the queue (dry run, nothing changed)" % (card_id, row[2])
    res = lift_block(card_id)
    if res["rc"] != 0:
        return False, "%s stays %s: %s" % (card_id, row[2], res["out"] or "the board refused")
    return True, "%s: %s -> %s" % (card_id, row[2], res["status"])


def retry_card(card_id, budget=None, dry_run=False, unblock=True, profile=None, body=None):
    """Raise a card's budget ceiling, reset the counter and let it run again. Returns a result dict.

    `body` is the card text to retry with (the coordinator's fix already written into it); default the card's
    own. The Budget line is rewritten in it and the result is written once: with the card's way out of triage
    (`specify_triage_task`) for a triaged card, with `hermes kanban edit --body` for any other. The card is acted
    on through the board it lives on."""
    with on_board(card_home_board(card_id)):
        return _retry_card(card_id, budget, dry_run, unblock, profile, body)


def _retry_card(card_id, budget, dry_run, unblock, profile, body):
    row = card_row(card_id)
    if not row:
        return {"ok": False, "why": "no such card: %s" % card_id}
    status, assignee = row[2], row[3]
    body = row[4] if body is None else body
    used = spent_tokens(card_id)
    budget = budget or max(int(used * 1.6), budget_floor())
    new_body, hits = re.subn(r"(?mi)^(Budget:).*$", "Budget: %d tokens" % budget, body or "")
    if not hits:
        new_body = (body or "").rstrip() + "\nBudget: %d tokens\n" % budget
    res = {"ok": True, "card": card_id, "status": status, "assignee": assignee, "spent": used,
           "budget": budget, "dry_run": bool(dry_run), "ledgers_moved": 0, "unblock": None}
    if dry_run:
        return res
    if status == "triage" and unblock:
        res["unblock"] = lift_block(card_id, profile, body=new_body)      # the one write, in the kernel's exit
    elif new_body != (row[4] or ""):
        r = _kanban(["edit", card_id, "--body", new_body])
        if r.returncode != 0:
            return {"ok": False, "why": "could not write the budget into the card: %s"
                                        % (r.stderr or r.stdout or "").strip()[-160:]}
    for path in ledger_files(card_id):
        try:
            os.replace(path, path + ".spent")
            res["ledgers_moved"] += 1
        except OSError:
            pass
    if unblock and status != "triage":
        res["unblock"] = lift_block(card_id, profile)
    return res


def decision_detail(rec, limit=160):
    """The one line of substance in a coordinator decision record (`crew_decision` event payload): the fix,
    the owner question, the reason or the problem, whichever the decision carries. One owner for the order,
    so the card graph, the diagnose pass and the owner's message all quote the same words."""
    for key in ("fix", "question", "why", "problem"):
        if isinstance(rec, dict) and rec.get(key):
            return " ".join(str(rec[key]).split())[:limit]
    return ""


IN_FLIGHT_STATUSES = ("triage", "ready", "running", "blocked", "review")


def status_cards(limit=8, board=None):
    """(cards, total): the crew cards in flight, newest first, each with the coordinator's last decision.

    A card is in flight while its status is in IN_FLIGHT_STATUSES and its body is a crew body. `decision` is the
    newest `crew_decision` payload (or None); `question` is its owner question while the card is still blocked
    on it: the decision is an ask_owner recorded after the card's newest block event (crew_notify's own rule). `total` counts every card in flight, `cards` only the newest `limit`. None when there is no board."""
    db = kanban_db(board)
    if not db:
        return None
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        rows = conn.execute(
            "select t.id, t.title, t.status, t.assignee, t.body, "
            "(select e.payload from task_events e where e.task_id = t.id and e.kind = 'crew_decision' "
            " order by e.id desc limit 1), "
            "(select e.id from task_events e where e.task_id = t.id and e.kind = 'crew_decision' "
            " order by e.id desc limit 1), "
            "coalesce((select max(e.id) from task_events e where e.task_id = t.id and e.kind in "
            " ('blocked', 'block_loop_detected', 'gave_up')), 0) from tasks t where t.status in (%s) order by t.created_at desc"
            % ",".join("?" * len(IN_FLIGHT_STATUSES)), IN_FLIGHT_STATUSES).fetchall()
    finally:
        conn.close()
    cards = []
    for cid, title, status, assignee, body, payload, decision_id, stop_id in rows:
        if not is_crew_body(body):
            continue
        try:
            decision = json.loads(payload) if payload else None
        except ValueError:
            decision = None
        if not isinstance(decision, dict):
            decision = None
        ask = (decision and decision.get("decision") == "ask_owner" and status == "blocked"
               and (decision_id or 0) > stop_id)
        # a card in triage is the kernel's second same-kind block: the coordinator tries to rewrite it out, and
        # when it has not, it waits for the owner's /crew-unstuck
        cards.append({"id": cid, "title": title or "", "status": status, "assignee": assignee or "-",
                      "decision": decision, "question": str(decision.get("question") or "") if ask else "",
                      "unstuck": status == "triage"})
    return cards[:limit], len(cards)


def _status_with_usage(text):
    """Prefix the shared allowance when this install has a configured governor or a usable credential."""
    try:
        import crew_usage
        line = crew_usage.status_line()
    except Exception:  # noqa: BLE001 - usage visibility must never break card status
        line = ""
    return (line + "\n" + text) if line else text


def status_text(limit=8, board=None, all_boards=False):
    """The /crew-status reply: one block per card in flight, its last coordinator decision and, when the card
    waits on the owner, the question. `board` names one board; `all_boards` walks every live board, each under
    its slug as a header; neither answers for the resolved board. A pinned run is refused every board but its own."""
    refusal = pin_refusal(board, everything=all_boards)
    if refusal:
        return "refused: %s" % refusal
    if all_boards:
        parts = []
        for slug in live_boards():
            got = status_cards(limit, slug)
            parts.append("== %s ==\n%s" % (slug, _status_blocks(got) if got and got[1] else "no cards in flight"))
        return _status_with_usage("\n\n".join(parts) or "no boards")
    if board and not board_is_live(board):
        return "no such board: %s" % board
    got = status_cards(limit, board)
    if got is None or not got[1]:
        return _status_with_usage("no cards in flight")
    return _status_with_usage(_status_blocks(got))


def _status_blocks(got):
    cards, total = got
    blocks = []
    for c in cards:
        lines = ["Title: %s\n  ID: %s    status: %s    assignee: %s" % (c["title"], c["id"], c["status"], c["assignee"])]
        d = c["decision"]
        if d:
            detail = decision_detail(d, 100)
            lines.append("  Coordinator: %s%s" % (d.get("decision", "?"), (" - " + detail) if detail else ""))
        if c["question"]:
            lines.append("  Needs you: %s" % c["question"])
        if c["unstuck"]:
            lines.append("  Needs you: /crew-unstuck %s" % c["id"])
        blocks.append("\n".join(lines))
    more = "\n\n(+%d more)" % (total - len(cards)) if total > len(cards) else ""
    return "open cards: %d\n\n%s%s" % (total, "\n\n".join(blocks), more)


def _board_meta(slug):
    try:
        with open(os.path.join(kanban_home(), "kanban", "boards", slug, "board.json"), encoding="utf-8-sig") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def board_title(slug):
    """The board's display name from its board.json, the slug when it has none."""
    return str(_board_meta(slug).get("name") or slug)


def board_project(slug):
    """The owner's Hermes project bound to `slug` (its name, else its id), or None: the project whose
    board_slug it is, else the one a board.json project_id names. Read-only."""
    path = os.path.join(owner_home(), "projects.db")
    if not os.path.isfile(path):
        return None
    meta_pid = str(_board_meta(slug).get("project_id") or "")
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        try:
            rows = conn.execute("select id, name, board_slug from projects where archived = 0").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    for pid, name, bound in rows:
        if _valid_board_slug(bound) == slug or (meta_pid and meta_pid == str(pid)):
            return str(name or pid)
    return None


def board_counts(slug):
    """{"crew": {status: n}, "plain": n}: the cards on the board that carry a crew body by status, and the
    plain ones (archived left out). Zero counts when the board has no readable file."""
    out = {"crew": {}, "plain": 0}
    db = board_db_path(slug)
    if not db or not os.path.exists(db):
        return out
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            rows = conn.execute("select status, body from tasks where status != 'archived'").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return out
    for status, body in rows:
        if is_crew_body(body):
            out["crew"][status] = out["crew"].get(status, 0) + 1
        else:
            out["plain"] += 1
    return out


def boards_report(cwd=None):
    """The /crew-boards data: every live board (slug, name, project, counts) and where this directory lands."""
    slug, _, source = resolve_board(cwd=cwd)
    return {"here": {"dir": os.path.abspath(cwd or os.getcwd()), "board": slug, "source": source},
            "boards": [{"slug": b, "name": board_title(b), "project": board_project(b), "counts": board_counts(b)}
                       for b in live_boards()]}


def boards_text(report):
    lines = []
    for b in report["boards"]:
        crew = b["counts"]["crew"]
        mix = ", ".join("%s %d" % (k, crew[k]) for k in sorted(crew)) or "none"
        name = "" if b["name"] == b["slug"] else " (%s)" % b["name"]
        lines.append("%s%s  project: %s  crew cards: %s  plain cards: %d"
                     % (b["slug"], name, b["project"] or "-", mix, b["counts"]["plain"]))
    here = report["here"]
    lines.append("this directory -> %s (%s)" % (here["board"], here["source"]))
    return "\n".join(lines)


def resume_entries(board=None):
    """Every crew card across the live boards (just `board` when given) that is down and could be continued:
    [{board, id, title, status, kind, why, ask, command}], boards in live_boards() order, newest card first.

    kind: "parked" - /crew-stop held it (parked_by_owner, no usage mark) and nothing else holds it; "usage-held" -
    the usage governor holds it, listed under the governor's own reason; "needs-you" - an open
    coordinator or proof question (`ask`, checked before the park, so a question parked by /crew-stop stays the
    owner's), a park on top of a block (resuming it would skip that block), or triage; "waiting" - a plan's
    mechanical close-out the coordinator waits with (crew_card.closeout_waiting): queued, never resumed by `all`;
    "blocked" - blocked for any other reason. Plain-bodied cards are never listed; a board that cannot be read is skipped."""
    out = []
    slugs = [board] if board else live_boards()
    if kanban_pin():
        slugs = [resolve_board()[0]]
    for slug in slugs:
        db = kanban_db(slug) if kanban_pin() else board_db_path(slug)
        if not db or not os.path.exists(db):
            continue
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
            try:
                rows = conn.execute(
                    "select t.id, t.title, t.status, t.body from tasks t "
                    "where t.status in ('triage', 'blocked', 'scheduled') order by t.created_at desc").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        for cid, title, status, body in rows:
            if not is_crew_body(body):
                continue
            entry = {"board": slug, "id": cid, "title": title or "", "status": status, "ask": "",
                     "command": "/crew-resume %s" % cid}
            wait = owner_wait(db, cid)
            held_usage = parked_by_usage(db, cid)
            held_take = taken_by_owner(db, cid)
            parked = parked_by_owner(db, cid) and not held_usage
            waiting = closeout_waiting(db, cid, status, body)
            if status == "triage":
                entry.update(kind="needs-you", why="the coordinator could not unstick it: in triage")
            elif waiting is not None:
                # a plan's close-out the loop closes itself once its children end: queued, not the owner's
                entry.update(kind="waiting", why="queued: the coordinator closes it once %s" % (
                    ("child card(s) %s end" % ", ".join(waiting[:4])) if waiting else "it runs the close-out proof"))
            elif held_take and not wait["held"]:
                entry.update(kind="taken", why="taken by you (/crew-take)",
                             command="/crew-resume %s" % cid)
            elif wait["ask"]:
                entry.update(kind="needs-you", why="the coordinator asked you" + (", then you stopped it" if parked
                                                                                  else ""), ask=wait["ask"])
            elif parked and wait["held"]:
                entry.update(kind="needs-you", why="blocked before you stopped it: %s" % wait["held"][:100])
            elif held_usage and not wait["ask"] and not wait["held"]:
                entry.update(kind="usage-held", why=usage_hold_text(db, cid))
            elif parked:
                entry.update(kind="parked", why="stopped by owner (/crew-stop)")
            elif status == "scheduled":
                continue
            else:
                entry.update(kind="blocked", why=wait["held"][:100] or "blocked")
            out.append(entry)
    return out


def resume_line(e):
    tail = ("  ask: %s" % e["ask"]) if e["ask"] else ""
    return "%s  %s  %s  [%s]  %s%s  -> %s" % (e["board"], e["id"], e["title"][:60], e["status"], e["why"], tail,
                                             e["command"])


def resume_text(target=None, board=None, dry_run=False):
    """The /crew-resume reply. No target lists what could be resumed; a card id resumes that card on whichever
    board holds it; `all` resumes every card the list shows as parked by the owner and prints the rest as
    'needs you' or 'not touched'. `dry_run` changes nothing. Every change goes through unstuck_card, i.e.
    through kernel verbs."""
    if board and not board_is_live(board):
        return "no such board: %s" % board
    target = (target or "").strip()
    if target and target != "all":
        with on_board(board):
            return unstuck_card(target, dry_run)[1]
    refusal = pin_refusal(board, everything=not board)
    if refusal:
        return "refused: %s" % refusal
    entries = resume_entries(board)
    if not entries:
        return "nothing to resume"
    if not target:
        return "\n".join(["resumable cards: %d" % len(entries)] + [resume_line(e) for e in entries])
    lines = []
    for e in entries:
        if e["kind"] == "parked":
            with on_board(e["board"]):
                done = unstuck_card(e["id"], dry_run)[1]
            lines.append("%s  %s" % (e["board"], done))
        elif e["kind"] == "usage-held":
            lines.append("held by the usage governor: %s  %s  %s  -> %s" % (e["board"], e["id"], e["why"], e["command"]))
        elif e["kind"] == "taken":
            lines.append("taken by you: %s  %s  %s  -> %s (resume all leaves it; /crew-resume %s hands it back)"
                         % (e["board"], e["id"], e["why"], "/crew-done %s" % e["id"], e["id"]))
        elif e["kind"] == "waiting":
            lines.append("waiting on its children (the coordinator closes it): %s  %s  %s"
                         % (e["board"], e["id"], e["why"]))
        elif e["kind"] == "needs-you":
            lines.append("needs you: %s  %s  %s%s" % (e["board"], e["id"], e["why"],
                                                      (" - " + e["ask"]) if e["ask"] else ""))
            lines.append("  answer it, then %s" % e["command"])
        else:
            lines.append("not touched (not parked by you): %s  %s  %s  -> %s"
                         % (e["board"], e["id"], e["why"], e["command"]))
    return "\n".join(lines)


def card_workspace(card_id):
    row = next((c for c in adopt_cards(card_home_board(card_id), card_id=card_id)), None)
    if row is None:
        return "", ""
    return (str(row.get("workspace_kind") or "").strip(), str(row.get("workspace_path") or "").strip())


def _git_text(path, args):
    try:
        done = subprocess.run(["git", "-C", path] + args, capture_output=True, text=True, timeout=30,
                              encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def _worker_notes_span(body):
    lines = (body or "").split("\n")
    for i, ln in enumerate(lines):
        if re.match(r"^\s*Worker notes:\s*$", ln):
            end = i + 1
            while end < len(lines):
                if not lines[end].strip() and any(re.match(r"^\s*[A-Za-z][^:]{0,40}:", lines[j])
                                                  for j in range(end + 1, min(end + 2, len(lines)))):
                    break
                end += 1
            return i, end
    return None


def human_body(body):
    span = _worker_notes_span(body)
    if not span:
        return body or ""
    lines = (body or "").split("\n")
    kept = lines[:span[0]] + lines[span[1]:]
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def _contract_brief(body):
    keys = (("GOAL", "Goal"), ("Artifact", "Artifact"), ("Lands at", "Lands at"),
            ("Constraints", "Constraints"), ("Done when", "Done when"))
    lines = []
    for key, label in keys:
        value = field(body, key)
        if value:
            lines.append("%s: %s" % (label, value))
    units = [u.strip() for u in (field(body, "Units") or "").split("|") if u.strip()]
    if not units:
        inside = False
        for line in (body or "").splitlines():
            if line.startswith("Units ("):
                inside = True
            elif inside and re.match(r"^\s+-\s+\S", line):
                units.append(line.strip()[2:].strip())
            elif inside:
                break
    if units:
        lines.append("Units:")
        lines += ["  - %s" % u for u in units]
    cmd = proof_cmd(body) or (re.search(r"^\s*proof command:\s*(.+)$", body or "", re.M | re.I).group(1).strip()
                              if re.search(r"^\s*proof command:\s*(.+)$", body or "", re.M | re.I) else "")
    lines.append("proof command: %s" % cmd if cmd else "proof command: (none named)")
    return "\n".join(lines)


def card_comments(db, card_id, limit=3):
    if not db:
        return []
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            have = {r[1] for r in conn.execute("pragma table_info(task_comments)")}
            if not {"body", "created_at"} <= have:
                return []
            rows = conn.execute("select author, body from task_comments where task_id = ? order by created_at desc, id desc limit ?",
                                (card_id, limit)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [{"author": a or "", "body": b or ""} for a, b in rows]


def take_brief(card_id, board=None):
    with on_board(board or card_home_board(card_id)):
        row = card_row(card_id)
        if not row:
            return "no such card: %s" % card_id
        _, title, status, _, body = row
        slug = resolve_board(board=board)[0] if (board or card_home_board(card_id)) else resolve_board()[0]
        kind, path = card_workspace(card_id)
        lines = ["%s  %s" % (card_id, title or ""), "board: %s  status: %s" % (slug, status)]
        if path:
            lines.append("workspace: %s (%s)" % (path, kind or "path"))
            branch = _git_text(path, ["branch", "--show-current"])
            if branch:
                lines.append("branch: %s" % branch)
            head = _git_text(path, ["rev-parse", "--short", "HEAD"])
            if head:
                lines.append("HEAD: %s" % head)
            status_out = _git_text(path, ["status", "--short"])
            lines.append("git status --short:")
            lines.append(status_out if status_out else "(clean)")
            stat = _git_text(path, ["diff", "--stat", "HEAD"])
            if stat:
                lines.append("uncommitted diff stat:")
                lines.append(stat)
        else:
            lines.append("workspace: none recorded; repo path: %s" % (project_primary() or os.getcwd()))
        if is_crew_body(body):
            lines += ["", "Contract:"]
            lines.append(_contract_brief(body))
        else:
            lines += ["", "Body:"]
            lines.append(human_body(body))
        if is_crew_body(body):
            stripped = human_body(body)
            if stripped != body:
                lines.append("(worker notes omitted)")
        comments = card_comments(kanban_db(), card_id)
        if comments:
            lines += ["", "Amendments:"]
            for c in reversed(comments):
                lines.append("- [%s] %s" % (c["author"], " ".join(c["body"].split())))
        return "\n".join(lines)


def take_text(card_id, board=None, force=False):
    refusal = owner_only_refusal("taking a card")
    if refusal:
        return "refused: %s" % refusal
    if board and not board_is_live(board):
        return "no such board: %s" % board
    with on_board(board or card_home_board(card_id)):
        row = card_row(card_id)
        if not row:
            return "no such card: %s" % card_id
        status = row[2]
        if status in ("done", "archived"):
            return "refused: %s is %s" % (card_id, status)
        db = kanban_db()
        if taken_by_owner(db, card_id):
            return take_brief(card_id, board)
        if status == "running" and not force:
            return ("refused: %s is running. Re-run with /crew-take %s --force to stop the worker first."
                    % (card_id, card_id))
        import crew_stop
        if status == "running" and force:
            with crew_stop.on_db(db):
                card = next((c for c in adopt_cards(board, card_id=card_id)), None)
                if card:
                    _lines, ok, _facts = crew_stop.stop_card(card, dry=False, reason=owner_take_reason(card_id))
                    if not ok:
                        return "refused: could not stop the running worker on %s" % card_id
        if parked_by_owner(db, card_id) and not taken_by_owner(db, card_id):
            lifted = _kanban(["unblock", card_id])
            if lifted.returncode != 0:
                return ("refused: %s is parked by its owner stop / the usage governor and could not be "
                        "lifted to take it: %s" % (card_id, ((lifted.stderr or lifted.stdout or "").strip()[-200:])))
        with crew_stop.on_db(db):
            word, out = crew_stop.park_card(card_id, False, reason=owner_take_reason(card_id))
        if word not in ("blocked", "scheduled", "block", "schedule", "already parked"):
            return "refused: could not take %s: %s %s" % (card_id, word, out[:200])
        try:
            kb, conn = kb_conn(db)
            try:
                kb.add_comment(conn, card_id, "owner", "taken by the owner (crew-take)")
            finally:
                conn.close()
        except Exception:
            pass
        _append_card_event(card_id, "crew_take", {"by": OWNER_BY, "ts": time.time()}, db=db)
        return take_brief(card_id, board)


def done_text(card_id, board=None, summary=None, override=None, timeout=300):
    refusal = owner_only_refusal("marking a card done")
    if refusal:
        return 4, "refused: %s" % refusal
    if override is not None and len((override or "").strip()) < 10:
        return 4, "refused: --override needs a reason of at least 10 characters"
    if board and not board_is_live(board):
        return 4, "no such board: %s" % board
    with on_board(board or card_home_board(card_id)):
        row = card_row(card_id)
        if not row:
            return 4, "no such card: %s" % card_id
        body = row[4] or ""
        db = kanban_db()
        taken = bool(taken_by_owner(db, card_id))
        if not taken and not override:
            return 4, ("refused: %s is not taken by you. Take it first (/crew-take %s), or pass "
                       "--override \"<reason>\"." % (card_id, card_id))
        _kind, path = card_workspace(card_id)
        cmd = close_proof_command(card_id)
        proof_state = "none"
        lines = []
        if cmd:
            proof_state = "FAIL"
            t0 = time.time()
            run = crew_safety.run_proof(cmd, path or None, timeout, crew_safety.proof_mode(card_id, cmd), card=card_id)
            shown = sanitize_text(run.out, 4000) if run.out else ""
            lines += ["proof command: %s" % cmd, "rc=%s" % run.rc]
            if run.blocked:
                lines.append("proof BLOCKED: %s" % run.blocked)
            elif shown:
                lines.append("proof output:")
                lines.append(shown)
            if not run.blocked:
                record_verdict(card_id, cmd, run.rc, run.out or "", time.time() - t0, by=OWNER_BY)
            if run.rc == 0 and not run.blocked:
                proof_state = "PASS"
        if proof_state == "PASS":
            okc, why = close_check(card_id, body, claimed_at(card_id))
            if not okc:
                lines.append("close check still refuses: %s" % why)
                return 1, "\n".join(lines)
            text = summary or _default_done_summary(card_id, path)
            r = _kanban(["complete", card_id, "--summary", text])
            if r.returncode != 0:
                lines.append("complete refused: %s" % ((r.stderr or r.stdout or "").strip()[-300:]))
                return 1, "\n".join(lines)
            lines.append("done: %s completed (proof PASS)." % card_id)
            _append_card_event(card_id, "crew_done", {"by": OWNER_BY, "proof": proof_state, "ts": time.time()}, db=db)
            return 0, "\n".join(lines)
        if override:
            reason = " ".join((override or "").split())
            comment = "owner override: %s; proof was %s" % (reason, proof_state if proof_state != "PASS" else "PASS")
            text = summary or _default_done_summary(card_id, path)
            try:
                kb, conn = kb_conn(db)
                try:
                    kb.add_comment(conn, card_id, "owner", comment)
                finally:
                    conn.close()
            except Exception:
                pass
            _append_card_event(card_id, "crew_done_override",
                               {"by": OWNER_BY, "reason": reason, "proof": proof_state, "ts": time.time()}, db=db)
            r = _kanban(["complete", card_id, "--force", "--summary", text])
            if r.returncode != 0:
                r = _kanban(["complete", card_id, "--summary", text])
            if r.returncode != 0:
                lines.append("complete refused: %s" % ((r.stderr or r.stdout or "").strip()[-300:]))
                return 1, "\n".join(lines)
            lines.append("done: %s completed by owner override (proof was %s)." % (card_id, proof_state))
            return 0, "\n".join(lines)
        lines.append("proof %s: %s is not closed." % (proof_state, card_id))
        if cmd:
            lines.append("To close anyway: /crew-done %s --override \"<reason at least 10 chars>\"" % card_id)
        else:
            lines.append("This card has no owner-confirmed proof command. To close anyway: "
                         "/crew-done %s --override \"<reason at least 10 chars>\"" % card_id)
        return 1, "\n".join(lines)


def _default_done_summary(card_id, path):
    if path:
        head = _git_text(path, ["rev-parse", "--short", "HEAD"])
        stat = _git_text(path, ["diff", "--stat", "HEAD"]).splitlines()
        tail = stat[-1].strip() if stat else "no uncommitted diff"
        if head:
            return "owner finished %s at %s (%s)" % (card_id, head, tail)
    return "owner finished %s" % card_id


def held_entries(board=None):
    out = []
    slugs = [board] if board else live_boards()
    if kanban_pin():
        slugs = [board] if board else [resolve_board()[0]]
    for slug in slugs:
        db = kanban_db(slug) if kanban_pin() else board_db_path(slug)
        if not db or not os.path.exists(db):
            continue
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
            try:
                rows = conn.execute(
                    "select id, title, status, body, workspace_path, last_failure_error from tasks "
                    "where status not in ('done','archived')").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        for cid, title, status, body, ws, err in rows:
            why = ""
            if parked_by_usage(db, cid):
                why = usage_hold_text(db, cid)
            elif status == "blocked" and _is_auth_block(db, cid, err):
                why = "provider credential rejected: re-add the key, then take it yourself"
                w = owner_wait(db, cid)
                if w.get("held"):
                    why = w["held"][:160]
            elif status == "blocked" and _is_transient_heal_block(db, cid):
                w = owner_wait(db, cid)
                why = w.get("held") or "blocked transient by the heal"
            if not why and _crashed_dirty(db, cid, ws):
                why = "newest run ended crashed/gave_up/timed_out with uncommitted work"
            if why:
                out.append({"board": slug, "id": cid, "title": title or "", "why": why,
                            "workspace": ws or "", "command": "/crew-take %s" % cid})
    return out


def _is_auth_block(db, cid, err=""):
    text = "%s" % (err or "")
    md = failure_policy()
    words = md.get("auth_words") if isinstance(md, dict) else None
    if words and any(w.lower() in text.lower() for w in words if isinstance(w, str)):
        return True
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            ev = conn.execute("select payload from task_events where task_id = ? and kind = 'blocked' "
                              "order by id desc limit 1", (cid,)).fetchone()
            heal = conn.execute("select payload from task_events where task_id = ? and kind = 'self_heal' "
                                "order by id desc limit 5", (cid,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    reason = ""
    if ev:
        try:
            reason = str((json.loads(ev[0] or "{}") or {}).get("reason") or "")
        except ValueError:
            reason = ""
    for row in heal:
        try:
            data = json.loads(row[0] or "{}") or {}
        except ValueError:
            continue
        if data.get("class") == "auth":
            return True
    return "credential rejected" in reason.lower() or "re-add the key" in reason.lower()


def _is_transient_heal_block(db, cid):
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            bk = conn.execute("select block_kind from tasks where id = ?", (cid,)).fetchone()
            heal = conn.execute("select payload from task_events where task_id = ? and kind = 'self_heal' "
                                "order by id desc limit 5", (cid,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if not bk or (bk[0] or "") != "transient":
        return False
    for row in heal:
        try:
            data = json.loads(row[0] or "{}") or {}
        except ValueError:
            continue
        if "blocked transient" in str(data.get("outcome") or "") or "blocked transient" in str(data.get("action") or ""):
            return True
    return False


def _crashed_dirty(db, cid, ws):
    if not ws:
        return False
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        try:
            row = conn.execute("select outcome, status from task_runs where task_id = ? order by id desc limit 1",
                               (cid,)).fetchone()
        finally:
            conn.close()
    except Exception:
        return False
    if not row:
        return False
    outcome = (row[0] or row[1] or "").lower()
    if outcome not in ("crashed", "gave_up", "timed_out"):
        return False
    return bool(_git_text(ws, ["status", "--short"]))


def held_text(board=None):
    entries = held_entries(board)
    if not entries:
        return "held - you could take these:\n(none)"
    lines = ["held - you could take these:"]
    for e in entries:
        lines.append("%s  %s  %s  why: %s%s  -> %s"
                     % (e["board"], e["id"], e["title"][:60], e["why"],
                        ("  workspace: " + e["workspace"]) if e["workspace"] else "", e["command"]))
    return "\n".join(lines)


ADOPT_ROLE_MAP = {"coder": "worker", "scout": "content", "writer": "content"}
ADOPT_STATUSES = ("todo", "ready")
ADOPT_HOLDS = ("blocked", "triage")
ADOPT_NOTES_HEAD = "Intake notes (the card's original body, quoted as written; never read as contract fields):"
ADOPT_FIELDS = ("role", "artifact", "audience", "done_when", "proof_cmd", "lands")


def owner_only_refusal(what):
    """The refusal text when this process is a card's run (a worker or the coordinator's turn), else ''. What
    `what` changes is the owner's to change: a model never rewrites a card's contract."""
    if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("CREW_COORDINATOR_TURN"):
        return "%s is the owner's call, not something to do from inside a card's run" % what
    return ""


def adopt_cards(board=None, card_id=None, statuses=None):
    """Plain-card candidates read straight from the board file (read-only): [{id, title, status, assignee, body,
    workspace_path, project_id, created_by, claimed}], newest first. `card_id` picks one card whatever its status;
    otherwise `statuses` filters (all when None)."""
    db = kanban_db(board)
    if not db:
        return []
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
    try:
        have = {r[1] for r in conn.execute("pragma table_info(tasks)")}
        want = ("id", "title", "status", "assignee", "body", "workspace_path", "workspace_kind", "project_id", "created_by",
                "claim_lock")
        cols = ", ".join(c if c in have else "null as %s" % c for c in want)
        sql, args = "select %s from tasks" % cols, ()
        if card_id:
            sql, args = sql + " where id = ?", (card_id,)
        elif statuses:
            sql, args = sql + " where status in (%s)" % ",".join("?" * len(statuses)), tuple(statuses)
        rows = conn.execute(sql + (" order by created_at desc, id desc" if "created_at" in have else " order by id desc"),
                            args).fetchall()
    finally:
        conn.close()
    keys = want[:-1] + ("claimed",)
    return [dict(zip(keys, r[:-1] + (bool(r[-1]),))) for r in rows]


def project_primary(project_id=None, board=None):
    """The primary folder of the owner's Hermes project `project_id`, else of the one bound to `board` (its board_slug,
    or the project_id its board.json names), or ''. Read-only."""
    path = os.path.join(owner_home(), "projects.db")
    if not os.path.isfile(path):
        return ""
    meta_pid = str(_board_meta(board).get("project_id") or "") if board else ""
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        try:
            rows = conn.execute("select id, board_slug, primary_path from projects where archived = 0").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    for want in (lambda r: project_id and str(r[0]) == str(project_id),
                 lambda r: board and _valid_board_slug(r[1]) == board,
                 lambda r: meta_pid and str(r[0]) == meta_pid):
        for r in rows:
            if want(r) and str(r[2] or "").strip():
                return str(r[2]).strip()
    return ""


def adopt_lands(card, board):
    """Where the card's work lands: its own workspace_path, else its project's (or the board's project's) primary
    folder, else the board's default_workdir, else ''."""
    own = str(card.get("workspace_path") or "").strip()
    if own:
        return own
    primary = project_primary(card.get("project_id"), board)
    if primary:
        return primary
    return str(_board_meta(board).get("default_workdir") or "").strip() if board else ""


def adopt_role(assignee, override=None):
    """The crew role a plain card's assignee becomes, following the installed lineup: the owner's choice (a ValueError
    when it is not a writer role of this crew), else the assignee itself when it names a writer role (coder -> coder
    on a lineup that has one), else ADOPT_ROLE_MAP's shipped role when that is a writer here (coder -> worker), else
    default_writer()."""
    writers = writer_roles()
    chosen = str(override or "").strip().lower()
    if chosen:
        if chosen not in writers:
            raise ValueError("role %r is not a writer role of this crew (%s)" % (chosen, ", ".join(writers)))
        return chosen
    name = str(assignee or "").strip().lower()
    if name in writers:
        return name
    mapped = ADOPT_ROLE_MAP.get(name)
    return mapped if mapped in writers else default_writer()


def adopt_refusals(card):
    out = []
    status = str(card.get("status") or "")
    if status == "running" or card.get("claimed"):
        out.append("running or claimed: a worker holds it, adopt it once it stops")
    if status in ("done", "archived"):
        out.append("%s: a finished card is history, open a new one instead" % status)
    if is_crew_body(card.get("body")):
        out.append("already a crew card")
    if probe_card(card.get("created_by")):
        out.append("a proof's probe card")
    return out


def adopt_plan(card, overrides=None, board=None, supersede=False, lift_hold=True):
    """What adopting `card` (a dict from adopt_cards) would do. Changes nothing.

    -> {card, board, status, from_assignee, assignee, role, refusals, contract, gaps, ready, body, diff, actions,
    supersede, lift}. `overrides` carries only what the owner typed (role, artifact, audience, done_when, proof_cmd,
    lands): the proof command is never drafted. `gaps` are the contract fields only the owner can give; `ready` means
    no refusal and no gap beyond the proof command (a card with none goes through with the verifier asking for it).
    `lift_hold` False (a bulk adopt) leaves a blocked or triaged card in its hold."""
    ov = {k: str(v).strip() for k, v in (overrides or {}).items() if k in ADOPT_FIELDS and str(v or "").strip()}
    role = adopt_role(card.get("assignee"), ov.get("role"))
    env = session_env()
    c = {"role": role, "title": card.get("title") or "", "goal": str(card.get("title") or "").strip(),
         "artifact": ov.get("artifact", ""), "audience": ov.get("audience", ""),
         "done_when": ov.get("done_when", ""), "proof_cmd": ov.get("proof_cmd", ""),
         "lands": ov.get("lands") or adopt_lands(card, board), "coordinator": coordinator_id(),
         "origin": env["origin"], "budget": default_budget(role), "constraints": "",
         "intake_notes": str(card.get("body") or "").strip()}
    c["verify"] = default_verify(c)
    gaps = contract_gaps(c)
    refusals = adopt_refusals(card)
    shown = dict(c)
    for key, label in REQUIRED:
        if not str(shown.get(key) or "").strip() and key != "proof_cmd":
            shown[key] = "(owner: %s)" % label
    body = render_body(shown)
    old = str(card.get("body") or "")
    diff = "\n".join(difflib.unified_diff(old.splitlines(), body.splitlines(), "current body", "adopted body",
                                          lineterm=""))
    assignee = role_profile(role)
    held = card.get("status") in ADOPT_HOLDS
    if held and supersede and not lift_hold:
        refusals.append("%s: a bulk adopt never lifts a hold, supersede this card on its own" % card.get("status"))
    if supersede:
        actions = ["open a new card for %s on board %s" % (assignee, board or "?"),
                   "archive %s and link both cards with comments" % card.get("id")]
    else:
        actions = ["edit %s body to the contract (original body quoted under Intake notes)" % card.get("id"),
                   "assign %s -> %s" % (card.get("id"), assignee),
                   "write the origin snapshot%s" % ((" with proof command: " + c["proof_cmd"]) if c["proof_cmd"]
                                                     else " with no proof command (the verifier asks you for one)"),
                   "drop the kernel notify subscription, comment 'adopted into crew'"]
        if held and lift_hold:
            actions.append("lift the %s hold" % card.get("status"))
        elif held:
            actions.append("leave the %s hold: a bulk adopt never lifts one (/crew-resume %s once it is answered)"
                           % (card.get("status"), card.get("id")))
        actions.append("note: an in-place card gets no role skill and no 60m runtime cap (--supersede does)")
    blocking = [g for g in gaps if g != "proof command"]
    return {"card": card.get("id"), "board": board, "status": card.get("status"),
            "from_assignee": card.get("assignee"), "assignee": assignee, "role": role, "refusals": refusals,
            "contract": c, "gaps": gaps, "ready": not refusals and not blocking, "body": body, "diff": diff,
            "actions": actions, "supersede": bool(supersede), "lift": bool(held and lift_hold)}


def adopt_plan_text(plan):
    lines = ["%s  [%s]  %s -> %s  board %s" % (plan["card"], plan["status"], plan["from_assignee"] or "-",
                                              plan["assignee"], plan["board"] or "?")]
    if plan["refusals"]:
        return "\n".join(lines + ["  refused: " + r for r in plan["refusals"]])
    c = plan["contract"]
    lines.append("  role %s  lands at %s  budget %s tokens  verify %s"
                 % (c["role"], c["lands"] or "(unknown)", c["budget"], c["verify"]))
    lines.append("  needs you: %s" % (", ".join(plan["gaps"]) or "nothing"))
    lines += ["  will: " + a for a in plan["actions"]]
    if plan["diff"]:
        lines += ["", plan["diff"]]
    return "\n".join(lines)


def _kanban_ok(args, board):
    r = _kanban(args, board=board)
    if r.returncode != 0:
        raise RuntimeError("hermes kanban %s failed: %s" % (args[0], (r.stderr or r.stdout or "").strip()[-200:]))
    return r


def drop_kernel_subscription(card_id, db=None):
    """Remove the notify subscription kanban_create's auto-subscribe wrote for a crew card, on the board file `db`
    (the resolved board when None). The kernel notifier would wake the chat on every blocked / review_requested /
    changes_requested / gave_up event, putting the owner back in every retry the coordinator handles; crew_notify
    reports the ending once, so a crew card has exactly one return path."""
    try:
        from pathlib import Path
        root = hermes_root()
        if root and root not in sys.path:
            sys.path.append(root)
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_db_notify as kbn
        conn = kbc.connect(Path(db)) if db else kbc.connect()
        try:
            for sub in kbn.list_notify_subs(conn, card_id):
                kbn.remove_notify_sub(conn, task_id=card_id, platform=sub["platform"],
                                      chat_id=sub["chat_id"], thread_id=sub.get("thread_id") or None)
        finally:
            conn.close()
        return True
    except Exception:
        return False


def apply_adoption(plan):
    """Carry `plan` out, in place or as a superseding card. Owner-only; refuses a plan with a refusal or a gap the
    owner has not filled (the proof command excepted). Every state change goes through `hermes kanban` verbs; the
    one direct write is the crew's own origin event (finish_card). -> {card, new_card, steps}."""
    refusal = owner_only_refusal("adopting a card")
    if refusal:
        raise ValueError(refusal)
    if plan["refusals"]:
        raise ValueError("%s: %s" % (plan["card"], "; ".join(plan["refusals"])))
    if not plan["ready"]:
        raise ValueError("%s: contract incomplete, the owner still owes: %s" % (plan["card"], ", ".join(plan["gaps"])))
    board, cid, c = plan["board"], plan["card"], dict(plan["contract"])
    moved = adopt_moved(plan)
    if moved:
        raise ValueError("%s: %s since the plan; plan it again" % (cid, moved))
    steps = []
    if plan["supersede"]:
        with on_board(board):
            res = open_card(c, allow_no_proof=not c["proof_cmd"])
        new_id = res.get("id")
        steps.append("opened %s" % new_id)
        _kanban_ok(["comment", cid, "superseded by crew card %s (adopted)" % new_id], board)
        _kanban_ok(["comment", new_id, "adopted from plain card %s, which is archived" % cid], board)
        _kanban_ok(["archive", cid], board)
        steps.append("archived %s" % cid)
        return {"card": cid, "new_card": new_id, "steps": steps}
    _kanban_ok(["edit", cid, "--body", plan["body"]], board)
    steps.append("body rewritten")
    _kanban_ok(["assign", cid, plan["assignee"]], board)
    steps.append("assigned %s" % plan["assignee"])
    with on_board(board):
        finish_card(cid, c, plan["assignee"])
        steps.append("origin recorded")
        steps.append("notify subscription dropped" if drop_kernel_subscription(cid, kanban_db())
                     else "notify subscription not touched")
        _kanban_ok(["comment", cid, "adopted into crew: role %s, was assigned to %s"
                    % (plan["role"], plan["from_assignee"] or "nobody")], board)
        steps.append("commented")
        if plan.get("lift"):
            lifted = lift_block(cid)
            steps.append("hold lifted: %s" % (lifted.get("out") or lifted.get("status")))
        elif plan["status"] in ADOPT_HOLDS:
            steps.append("%s hold left in place" % plan["status"])
    return {"card": cid, "new_card": None, "steps": steps}


def adopt_moved(plan):
    """Why the card no longer matches its plan, read fresh from its board right before the first change, or '':
    it is gone, a worker claimed or runs it, or its status moved (the dispatcher may have picked up a ready card
    between the plan and the apply)."""
    fresh = adopt_cards(plan["board"], card_id=plan["card"])
    if not fresh:
        return "the card is gone"
    now = fresh[0]
    if now.get("status") == "running" or now.get("claimed"):
        return "a worker claimed it"
    if now.get("status") != plan["status"]:
        return "its status moved %s -> %s" % (plan["status"], now.get("status"))
    if is_crew_body(now.get("body")):
        return "it became a crew card"
    return ""


ADOPT_FILE_KEYS = {"artifact": "artifact", "for": "audience", "done_when": "done_when", "proof_cmd": "proof_cmd",
                   "role": "role", "lands": "lands"}


def adopt_emit_fields(path, cards, plans):
    """Write the per-card fields file (JSON lines, one object per card) the owner fills in; read as data later."""
    with open(path, "w", encoding="utf-8") as fh:
        for card, plan in zip(cards, plans):
            row = {"id": card["id"], "title": card.get("title") or "", "status": card.get("status") or "",
                   "assignee": card.get("assignee") or "", "role": plan["role"], "lands": plan["contract"]["lands"],
                   "artifact": "", "for": "", "done_when": "", "proof_cmd": ""}
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def adopt_read_fields(path):
    """The fields file as data: {card id: overrides keyed like adopt_plan's}. Nothing in it is executed or evaluated;
    a line that is not a JSON object with a string id, or a non-string value, is a ValueError naming the line."""
    out = {}
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError("%s line %d: not JSON (%s)" % (path, n, exc)) from exc
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
                raise ValueError("%s line %d: expected an object with a string id" % (path, n))
            ov = {}
            for key, name in ADOPT_FILE_KEYS.items():
                val = row.get(key, "")
                if not isinstance(val, str):
                    raise ValueError("%s line %d: %s must be a string" % (path, n, key))
                if val.strip():
                    ov[name] = val.strip()
            out[row["id"].strip()] = ov
    return out


def adopt_run(card=None, board=None, all_plain=False, statuses=ADOPT_STATUSES, overrides=None, apply=False,
              supersede=False, yes=False, emit_fields=None, fields_file=None):
    """The /crew-adopt command: (rc, text, plans). Plan only unless `apply`; a bulk apply also needs `yes`.

    `emit_fields` (--all-plain, plan only) writes the per-card fields file; `fields_file` reads per-card overrides
    from it (they win over the flags): a card whose line still lacks artifact, for or done_when is reported as
    needing the owner and left alone. A bulk apply refuses one shared artifact or done_when for several cards."""
    if emit_fields and (not all_plain or apply or fields_file):
        raise ValueError("--emit-fields is plan only and needs --all-plain (no --apply, no --fields-file)")
    if fields_file and not all_plain:
        raise ValueError("--fields-file needs --all-plain")
    if bool(card) == bool(all_plain):
        raise ValueError("name one card (--card ID) or --all-plain")
    if apply:
        refusal = owner_only_refusal("adopting a card")
        if refusal:
            raise ValueError(refusal)
        if all_plain and not yes:
            raise ValueError("--apply with --all-plain changes every eligible card: add --yes")
    if board and not board_is_live(board):
        raise ValueError("no such board: %s" % board)
    refusal = pin_refusal(board)
    if refusal:
        raise ValueError(refusal)
    board = board or (card_home_board(card) if card else None) or resolve_board()[0]
    if card:
        cards = adopt_cards(board, card_id=card)
        if not cards:
            raise ValueError("no card %s on board %s" % (card, board))
    else:
        cards = [c for c in adopt_cards(board, statuses=tuple(statuses)) if not adopt_refusals(c)]
    shared = {k for k, v in (overrides or {}).items() if k in ("artifact", "done_when") and str(v or "").strip()}
    if apply and all_plain and len(cards) > 1 and shared:
        raise ValueError("one shared %s cannot go on %d cards: put each card's own in --fields-file "
                         "(--emit-fields writes it)" % (" / ".join(sorted(shared)).replace("_", "-"), len(cards)))
    per_card = adopt_read_fields(fields_file) if fields_file else {}
    plans = [adopt_plan(c, {**(overrides or {}), **per_card.get(c["id"], {})}, board, supersede, lift_hold=bool(card))
             for c in cards]
    if emit_fields:
        adopt_emit_fields(emit_fields, cards, plans)
        return 0, ("wrote %d card(s) to %s: fill artifact, for, done_when (proof_cmd is optional), then run with "
                   "--fields-file; nothing was changed" % (len(plans), emit_fields)), plans
    if not plans and not per_card:
        return 0, "no plain cards to adopt on board %s" % board, plans
    lines = [adopt_plan_text(p) for p in plans]
    rc = 0
    if fields_file:
        known = {c["id"] for c in cards}
        for cid in per_card:
            if cid not in known:
                lines.append("unknown id in %s: %s is not an eligible plain card on board %s" % (fields_file, cid, board))
                rc = 4
    if apply:
        for p in plans:
            blocking = [g for g in p["gaps"] if g != "proof command"]
            if fields_file and not p["refusals"] and blocking:
                lines.append("needs you: %s not adopted, still empty: %s" % (p["card"], ", ".join(blocking)))
                continue
            try:
                done = apply_adoption(p)
                lines.append("adopted %s%s: %s" % (done["card"], (" -> " + done["new_card"]) if done["new_card"] else "",
                                                   "; ".join(done["steps"])))
            except (ValueError, RuntimeError) as exc:
                lines.append("not adopted: %s" % exc)
                rc = 4
    else:
        lines.append("plan only: nothing changed. Add --apply (CLI) or `apply` (slash) to carry it out.")
    return rc, "\n\n".join(lines), plans


def ledger_spent(card_id):
    """(used, budget) over every budget ledger of the card, this home and every profile home, the
    `.spent` copies a retry keeps included: what the card has cost so far and what it was given."""
    used = budget = 0
    base = base_home()
    roots = [os.path.join(base, "crew", "budget")]
    profdir = os.path.join(base, "profiles")
    if os.path.isdir(profdir):
        for name in sorted(os.listdir(profdir)):
            roots.append(os.path.join(profdir, name, "crew", "budget"))
    for root in roots:
        for suffix in ("", ".spent"):
            path = os.path.join(root, card_id + ".json" + suffix)
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                used = max(used, int(data.get("used") or 0))
                budget = max(budget, int(data.get("budget") or 0))
            except (OSError, ValueError, TypeError, AttributeError):
                continue
    return used, budget


def retry_text(res):
    """The words `retry` prints for a retry_card result (the CLI and the Hermes Desktop Retry button share them)."""
    if not res["ok"]:
        return res["why"]
    lines = ["card %s  status=%s  assignee=%s" % (res["card"], res["status"], res["assignee"]),
             "spent so far: %s tokens  new ceiling: %s tokens" % (format(res["spent"], ","), format(res["budget"], ","))]
    if res["dry_run"]:
        lines.append("would rewrite the Budget line and unblock %s" % res["card"])
        return "\n".join(lines)
    lines.append("budget line rewritten, %d ledger(s) kept as *.spent, counter resets" % res["ledgers_moved"])
    if res["unblock"]:
        lines.append("unblock: %s (rc=%d)" % (res["unblock"]["out"], res["unblock"]["rc"]))
    return "\n".join(lines)


def cmd_retry(args):
    res = retry_card(args.card, budget=args.budget, dry_run=args.dry_run,
                     unblock=not args.no_unblock,
                     profile=args.profile or (owner_profile() if owner_profile() != "default" else None))
    print(retry_text(res))
    return 0 if res["ok"] else 2


def _pct(values, q):
    if not values:
        return 0
    vals = sorted(values)
    idx = min(len(vals) - 1, int(round((len(vals) - 1) * q)))
    return vals[idx]


def cmd_stats(args):
    """Tokens per card and first-pass verifier rate - the two numbers the research says to watch."""
    db = kanban_db()
    cards = []
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        sql = "select id from tasks"
        params = ()
        if args.days:
            sql += " where coalesce(started_at, created_at) > ?"
            params = (time.time() - args.days * 86400,)
        cards = [r[0] for r in conn.execute(sql, params).fetchall()]
        conn.close()
    except Exception as exc:
        print("cannot read the board: %s" % exc)
        return 2
    first_pass = 0
    verified = 0
    fails_before_pass = []
    tokens = []
    worst = []
    for cid in cards:
        fp = first_pass(cid)
        if fp:
            verified += 1
            first = fp["first_pass"]
            n_fail = fp["fails"]
            fails_before_pass.append(n_fail)
            if first:
                first_pass += 1
            elif n_fail >= 2:
                worst.append((n_fail, cid))
        spent = spent_tokens(cid)
        if spent:
            tokens.append(spent)
    rate = (100.0 * first_pass / verified) if verified else 0.0
    print("cards on the board: %d   with a verdict: %d" % (len(cards), verified))
    print("first-pass verifier rate: %.1f%% (%d of %d passed on the first verifier run)"
          % (rate, first_pass, verified))
    print("fail rounds before a pass: median %s, p90 %s, max %s"
          % (_pct(fails_before_pass, 0.5), _pct(fails_before_pass, 0.9),
             max(fails_before_pass) if fails_before_pass else 0))
    print("tokens per card: median %s, p75 %s, p90 %s, max %s (n=%d)"
          % (fmt_tokens(_pct(tokens, 0.5)), fmt_tokens(_pct(tokens, 0.75)),
             fmt_tokens(_pct(tokens, 0.9)), fmt_tokens(max(tokens) if tokens else 0), len(tokens)))
    for n_fail, cid in sorted(worst, reverse=True)[:3]:
        print("  needs the owner: %s had %d failed verifications" % (cid, n_fail))
    return 0


def fmt_tokens(n):
    n = int(n or 0)
    if n >= 1000000:
        return "%.1fM" % (n / 1000000.0)
    if n >= 1000:
        return "%.0fk" % (n / 1000.0)
    return str(n)


def cmd_adopt(args):
    overrides = {"role": args.role, "artifact": args.artifact, "audience": getattr(args, "for"),
                 "done_when": args.done_when, "proof_cmd": args.proof_cmd, "lands": args.lands}
    rc, text, plans = adopt_run(card=args.card, board=args.board, all_plain=args.all_plain,
                                statuses=[s.strip() for s in args.status.split(",") if s.strip()],
                                overrides=overrides, apply=args.apply, supersede=args.supersede, yes=args.yes,
                                emit_fields=args.emit_fields, fields_file=args.fields_file)
    if args.json:
        print(json.dumps({"plans": [{k: v for k, v in p.items() if k != "diff"} for p in plans],
                          "applied": bool(args.apply and rc == 0), "report": text}, indent=1))
    else:
        print(text)
    return rc


def cmd_show_contract(args):
    row = card_row(args.card)
    if not row:
        print("no such card: %s" % args.card)
        return 2
    print("card: %s  status: %s  assignee: %s" % (row[0], row[2], row[3]))
    for key in ("Role", "Verify", "Budget", "GOAL", "Artifact", "Lands at", "For", "Constraints",
                "Done when", "proof command"):
        val = field(row[4], key)
        if val:
            print("%s: %s" % (key, val))
    snap = proof_snapshot(args.card)
    if snap is not None and snap != proof_cmd(row[4]):
        print("proof command at open (the one a PASS line counts for): %s" % (snap or "(none)"))
    return 0


def reexec_under_hermes_python(script):
    """Start `script` again under the Hermes venv's python when this one cannot import hermes_cli (a script run
    as plain `python3`): the few kernel calls with no `hermes kanban` command (leaving triage with a body,
    clearing a stale failure) need it. Returns when no switch is needed or possible; never loops."""
    if os.environ.get("CREW_REEXEC") == "1":
        return
    try:
        import hermes_cli  # noqa: F401
        return
    except ImportError:
        pass
    py = hermes_python()
    # abspath, not realpath: a venv's python is a symlink to the very binary a bare run uses, and is the one
    # whose site-packages count, so the two must not compare equal.
    if py and os.path.abspath(py) != os.path.abspath(sys.executable):
        os.environ["CREW_REEXEC"] = "1"
        if IS_WINDOWS:
            # Windows has no exec: os.execv starts the new process and ends this one at once with status 0, so a
            # caller waiting on this script (a proof running `verdict`) would see success before the work ran.
            sys.exit(subprocess.call([py, script] + sys.argv[1:]))
        os.execv(py, [py, script] + sys.argv[1:])


def main():
    reexec_under_hermes_python(SELF)
    ap = argparse.ArgumentParser(description="crew contract cards and verdicts")
    ap.add_argument("--board", default=None, metavar="SLUG",
                    help="board to act on (default: a pinned board, CREW_BOARD, the board of this folder's Hermes "
                         "project, else Hermes's current board; a command naming --card follows that card's board)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    for name in ("title", "goal", "role", "artifact", "lands", "audience", "done-when", "proof-cmd",
                 "constraints", "assignee", "max-runtime", "units", "brief", "brief-source",
                 "model", "provider"):
        o.add_argument("--" + name, default=None)
    o.add_argument("--verify", default=None, choices=list(VERIFY_MODES),
                   help="proof: the writer proves it and the coordinator audits it; independent: a verifier "
                        "session runs it too (default: proof when a proof command is named)")
    o.add_argument("--proof-mode", default=None, choices=list(PROOF_MODES),
                   help="the owner's choice at intake: safe (Hermes stops a flagged proof and asks) or brave")
    o.add_argument("--route", default=None, metavar="CLASS",
                   choices=["auto", "short", "code", "doc", "agentic", "research"],
                   help="let the model router pick this card's worker model "
                        "(worker_route.py plan --class CLASS); the pick is pinned on the card")

    og = sub.add_parser("origin", help="where this card came from: own record, else inherited")
    og.add_argument("--card", required=True)

    rl = sub.add_parser("release", help="lift the dispatcher's hold on a card moved to a fresh model")
    rl.add_argument("--card", required=True)

    rr = sub.add_parser("reroute", help="a quota wall: re-pin the card on a fresh pick, or block it")
    rr.add_argument("--card", required=True)
    rr.add_argument("--model", default=None, help="the model that hit the wall")
    rr.add_argument("--provider", default=None, help="its Hermes provider id")
    rr.add_argument("--reason", default=None)
    rr.add_argument("--force-model", default=None, help="tests: apply this pick instead of asking")
    rr.add_argument("--force-provider", default=None)

    r = sub.add_parser("route", help="ask the model router for one pick (no card opened)")
    r.add_argument("--class", dest="route_class", default="code",
                   choices=["short", "code", "write", "doc", "agentic", "research"])
    r.add_argument("--task", default="", help="short task label for the routing log")
    r.add_argument("--no-log", action="store_true", help="do not write the pick to routing.jsonl")
    o.add_argument("--origin", default=None,
                   help="chat that opened the card, <platform>:<chat id> (e.g. "
                        "zulip:stream:<stream>|<topic>); its done report goes back there. "
                        "No default: without it the card stays silent when it ends")
    o.add_argument("--budget", type=int, default=None)
    o.add_argument("--parent", action="append", default=[])
    o.add_argument("--allow-no-proof-cmd", action="store_true")
    o.add_argument("--allow-expensive", default=None, metavar="REASON",
                   help="record a reason and pin a model above the role's model_ceiling anyway")
    o.add_argument("--dry-run", action="store_true")
    o.add_argument("--json", action="store_true")
    p = sub.add_parser("plan")
    p.add_argument("--spec", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    v = sub.add_parser("verdict")
    v.add_argument("--card", required=True)
    v.add_argument("--command", default=None,
                   help="run this check instead of the card's proof command (extra evidence)")
    v.add_argument("--timeout", type=int, default=300)
    v.add_argument("--no-hand-back", action="store_true",
                   help="record and report only: a second FAIL does not return or block the card (the coordinator "
                        "loop runs verdicts for a card it is deciding about, and moves the card itself)")
    v.add_argument("--by", default=None,
                   help="profile named on the verdict line (the coordinator loop runs outside its own profile)")
    v.add_argument("--for-event", type=int, default=None,
                   help="the `completed` event this run audits (the coordinator loop's audit: one line per event)")
    pr = sub.add_parser("progress")
    pr.add_argument("--card", required=True)
    pr.add_argument("--unit", default=None)
    pr.add_argument("--pass", dest="pass_", action="store_true", default=None)
    pr.add_argument("--fail", dest="pass_", action="store_false")
    pr.add_argument("--evidence", default=None)
    pr.add_argument("--by", default="writer", choices=["writer", "verifier"])
    st = sub.add_parser("stats")
    st.add_argument("--days", type=int, default=0)
    c = sub.add_parser("closeout")
    c.add_argument("--cards", required=True)
    r = sub.add_parser("retry")
    r.add_argument("--card", required=True)
    r.add_argument("--budget", type=int, default=None,
                   help="new ceiling; default is 1.6x what was spent, with a floor")
    r.add_argument("--profile", default=None, help="profile that owns the board (default: the owner profile)")
    r.add_argument("--no-unblock", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    bd = sub.add_parser("boards", help="every live board: name, Hermes project, crew cards by status, plain cards, "
                                       "and the board this directory lands on")
    bd.add_argument("--json", action="store_true")
    sp = sub.add_parser("status", help="the crew cards in flight on the resolved board, or --all boards")
    sp.add_argument("--all", action="store_true", dest="all_boards")
    sub.add_parser("usage", help="show the shared provider usage meters and governor level (read-only)")
    rs = sub.add_parser("resume", help="no argument: list what could be resumed on every board; a card id resumes it "
                                       "wherever it lives; all resumes every card /crew-stop parked")
    rs.add_argument("target", nargs="?", default=None, help="a card id or all")
    rs.add_argument("--dry-run", action="store_true")
    tk = sub.add_parser("take", help="park a card for the owner and print the human brief (owner-only)")
    tk.add_argument("--card", required=True)
    tk.add_argument("--force", action="store_true", help="stop a running worker first, then take")
    dn = sub.add_parser("done", help="run the card's own proof and close it on PASS (owner-only; --override closes on FAIL/none)")
    dn.add_argument("--card", required=True)
    dn.add_argument("--summary", default=None)
    dn.add_argument("--override", default=None, metavar="REASON", help="close despite FAIL/none, recorded (min 10 chars)")
    dn.add_argument("--timeout", type=int, default=300)
    sub.add_parser("held", help="cards you could take: governor holds, dead-key blocks, transient heals, crashed dirty work (read-only)")
    s = sub.add_parser("show-contract")
    s.add_argument("--card", required=True)
    ad = sub.add_parser("adopt", help="turn a plain card into a crew card in place (or --supersede it); prints the plan "
                                      "and the body diff, changes nothing without --apply")
    ad.add_argument("--board", dest="board", default=argparse.SUPPRESS, metavar="SLUG")
    ad.add_argument("--card", default=None)
    ad.add_argument("--all-plain", action="store_true", help="every eligible plain card on the board (plan only "
                                                             "unless --apply --yes)")
    ad.add_argument("--status", default=",".join(ADOPT_STATUSES), help="with --all-plain: statuses to take")
    for name in ("role", "artifact", "for", "done-when", "proof-cmd", "lands"):
        ad.add_argument("--" + name, default=None)
    ad.add_argument("--emit-fields", default=None, metavar="FILE", help="with --all-plain (plan only): write one "
                    "JSON line per eligible card for the owner to fill in")
    ad.add_argument("--fields-file", default=None, metavar="FILE", help="with --all-plain: per-card artifact, for, "
                    "done_when, proof_cmd, role, lands from that file; cards with an empty required field are not adopted")
    ad.add_argument("--apply", action="store_true")
    ad.add_argument("--yes", action="store_true")
    ad.add_argument("--supersede", action="store_true")
    ad.add_argument("--json", action="store_true")
    pc = sub.add_parser("proof-check", help="read-only: would a proof command run in safe mode? ok | flagged: "
                                            "<reason> | hardline: <reason>")
    pc.add_argument("--command", required=True)
    sub.add_parser("safety", help="print the permanent proof-safety mode (safe or brave); /crew-safety sets it")
    w = sub.add_parser("watch", help="wait for the card's ending or owner question, print it, exit (crew_watch.py; "
                                     "the intake runs it as a background terminal so the session is told)")
    w.add_argument("--card", required=True)
    w.add_argument("--poll", type=int, default=None)
    w.add_argument("--lifetime", type=int, default=None)
    w.add_argument("--md", action="store_true", help="the ending as markdown with the Desktop pointer last "
                                                      "(Hermes Desktop renders chat as markdown)")
    le = sub.add_parser("lesson", help="record a lesson for a role (crew_lessons.py): the plugin adds it to that "
                                       "role's later turns; use this, never edit a skill")
    le.add_argument("--role", required=True, help="a crew role (%s) or all (comma list)" % ", ".join(all_roles()))
    le.add_argument("--text", required=True, help="one or two lines")
    args = ap.parse_args()
    try:
        board = args.board or card_home_board(getattr(args, "card", None))
    except ValueError as exc:
        print("refused: %s" % exc)
        return 4
    if board:
        # the env, not on_board(): the crew modules this run imports (crew_watch, crew_notify) load their own
        # crew_card, and a proof or helper it starts must land on the same board
        os.environ["CREW_BOARD"] = board
    return run_command(args)


def run_command(args):
    try:
        if args.cmd == "open":
            spec = {k.replace("-", "_"): getattr(args, k.replace("-", "_")) for k in
                    ("title", "goal", "role", "artifact", "lands", "audience", "done-when", "proof-cmd",
                     "constraints", "assignee", "max-runtime", "brief", "brief_source",
                     "model", "provider", "route", "verify", "proof_mode")}
            spec["budget"] = args.budget
            spec["origin"] = args.origin
            spec["allow_expensive"] = args.allow_expensive
            res = open_card(spec, dry_run=args.dry_run, allow_no_proof=args.allow_no_proof_cmd,
                            parents=args.parent)
            print(json.dumps(res, indent=1) if args.json else
                  "Created %s  assignee=%s  role=%s  budget=%s tokens%s%s" % (
                      res.get("id", "(dry run)"), res.get("assignee") or res.get("argv"), res["role"],
                      res["budget"], ("\nNote: " + res["budget_note"]) if res.get("budget_note") else "",
                      ("\nowner brief recorded" if res.get("brief_recorded") else "",
                       ("\nworker model pinned by the router: %s / %s"
                        % (res["route"]["provider"], res["route"]["model"]))
                       if res.get("route") else "")))
            return 0
        if args.cmd == "origin":
            found, src, hops = origin_of(args.card)
            print(json.dumps({"card": args.card, "origin": found.get("origin") or "",
                              "session": found.get("session") or "",
                              "source_card": src, "hops": hops,
                              "inherited": bool(found.get("inherited")),
                              "chat_type": found.get("chat_type") or ""}, indent=2))
            return 0 if found else 1
        if args.cmd == "release":
            print(json.dumps({"card": args.card, "released": release_hold(args.card)}, indent=2))
            return 0
        if args.cmd == "reroute":
            res = reroute_after_wall(args.card, model=args.model, provider=args.provider,
                                     reason=args.reason or "quota wall",
                                     force_pick=({"provider": args.force_provider,
                                                  "model": args.force_model, "why": "forced by --force"}
                                                 if args.force_model and args.force_provider else None))
            print(json.dumps(res, indent=2, default=str))
            return 0
        if args.cmd == "route":
            pick = route_pick(args.route_class, args.task or "", no_log=args.no_log)
            print(json.dumps(pick or {"provider": None, "model": None,
                                      "why": "no router pick (router absent or it said parent)"},
                             indent=2))
            return 0 if pick else 1
        if args.cmd == "plan":
            with open(args.spec, encoding="utf-8") as fh:
                spec = json.load(fh)
            res = run_plan(spec, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                print("parent %s (%s) released=%s" % (res["parent"].get("id"), res["parent"].get("assignee"),
                                                      res["parent_released"]))
                for m in res["children"]:
                    print("child  %s  assignee=%s  role=%s" % (m.get("id"), m.get("assignee"), m.get("role")))
                print("close-out %s (%s)" % (res["closeout"].get("id"), res["closeout"].get("assignee")))
            return 0
        if args.cmd == "verdict":
            return cmd_verdict(args)
        if args.cmd == "closeout":
            return cmd_closeout(args)
        if args.cmd == "progress":
            return cmd_progress(args)
        if args.cmd == "retry":
            return cmd_retry(args)
        if args.cmd == "show-contract":
            return cmd_show_contract(args)
        if args.cmd == "boards":
            report = boards_report()
            print(json.dumps(report, indent=2) if args.json else boards_text(report))
            return 0
        if args.cmd == "status":
            print(status_text(board=args.board, all_boards=args.all_boards))
            return 0
        if args.cmd == "usage":
            import crew_usage
            print(crew_usage.command_text())
            return 0
        if args.cmd == "resume":
            print(resume_text(args.target, board=args.board, dry_run=args.dry_run))
            return 0
        if args.cmd == "take":
            print(take_text(args.card, board=args.board, force=args.force))
            return 0
        if args.cmd == "done":
            rc, text = done_text(args.card, board=args.board, summary=args.summary,
                                 override=args.override, timeout=args.timeout)
            print(text)
            return rc
        if args.cmd == "held":
            print(held_text(board=args.board))
            return 0
        if args.cmd == "adopt":
            return cmd_adopt(args)
        if args.cmd == "proof-check":
            print(crew_safety.proof_check(args.command))
            return 0
        if args.cmd == "safety":
            print(crew_safety.permanent_mode())
            return 0
        if args.cmd == "watch":
            import crew_watch
            return crew_watch.main(["--card", args.card] + (["--poll", str(args.poll)] if args.poll else [])
                                   + (["--lifetime", str(args.lifetime)] if args.lifetime else [])
                                   + (["--md"] if args.md else []))
        if args.cmd == "lesson":
            import crew_lessons
            return crew_lessons.main(["add", "--role", args.role, "--text", args.text])
        if args.cmd == "stats":
            return cmd_stats(args)
    except ValueError as exc:
        print("refused: %s" % exc)
        return 4
    except Exception as exc:
        print("error: %s: %s" % (type(exc).__name__, exc))
        return 2
    return 2


if __name__ == "__main__":
    import crew_proc
    crew_proc.utf8_stdio()
    sys.exit(main())
