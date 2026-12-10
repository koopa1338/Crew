#!/usr/bin/env python3
"""The crew's mechanical remedies: fix what the crew can fix without a decision, as a library.

A card must not sit still for a reason the crew can resolve on its own. Every class below has a
deterministic remedy and a proof. crew_coordinator.py calls `heal_card` first for every card it is about
to decide on; a card healed here is done for that pass, and anything a remedy cannot fix goes on to the
coordinator's decision turn (there is no second, escalate-once path any more).

  dead_model      a ready card held on a quota/auth error from a model it is still pinned to
                  -> ask the router for a fresh pick, re-pin, lift the hold; if no pick fits the
                  remedy says so (`fixed: False`) and the coordinator decides
  stale_verify    a blocked card whose own proof command now exits 0 -> the block is stale, put
                  the card back in the queue with the output attached. Never a card the verifier
                  blocked (crew_card.verifier_block): its judgement is not the proof's to override

Every remedy takes exactly (card, dry) and returns a result dict with `class`, `card`, `action`
and `fixed` (True when the card no longer needs a decision).
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import crew_result  # noqa: E402 - the words of the thrash stop's block reason
import crew_safety  # noqa: E402 - the one runner of a proof command
import crew_card  # noqa: E402 - the board and the Hermes home the defaults below come from
KANBAN_DB = os.environ.get("KANBAN_DB") or crew_card.safe_kanban_db() or os.path.join(crew_card.default_home(), "kanban.db")
BLOCKER_WORDS = ("quota", "rate", "429", "403", "forbidden", "billing", "subscription",
                 r"auth(?!or\b)", "access denied", "permission denied", "invalid api key")
DEAD_MODEL_WORDS = ("quota", "rate", "429", "403")
AUTH_WORDS = ("401", "unauthorized", "invalid credential", "invalid api key", "no available entries")
# Matched from a word start, so "rate" cannot fire inside "moderate" and "auth" cannot fire inside
# "author" - a healthy card sent down the dead-model heal is the cost of that false positive.
BLOCKER_RX = re.compile(r"(?<![a-z0-9])(?:%s)" % "|".join(BLOCKER_WORDS))

# ---- failure signature: what 'failed the same way' means -------------------------------------
FAILED_RUN_STATUSES = ("crashed", "rate_limited", "timed_out", "blocked", "spawn_failed", "failed")
ESCALATION_REPEATS = 2
HEAL_ACTIONS = {"timeout": "block_transient", "tool_error": "block_owner", "spawn_failed": "block_transient"}

_WALL_KINDS = (
    # first: the stop's own reason carries the last failed call's note, which can hold any other kind's words
    ("thrash", (crew_result.THRASH_REASON,)),
    ("quota", ("quota", "rate limit", "rate_limit", "rate_limited", "429", "billing", "subscription",
               "credits", "free-models-per-day")),
    ("auth", ("auth", "403", "forbidden", "invalid api key", "permission denied", "access denied")),
    ("timeout", ("timed out", "timeout", "timed_out")),
    ("spawn_failed", ("spawn", "no such file", "not found", "eacces")),
    ("tool_error", ("tool error", "traceback", "exception", "syntaxerror", "importerror",
                    "typeerror", "valueerror")),
    ("proof_failed", ("proof", "verdict", "rc=1", "failed verification", "assert", "test failed")),
)


def _policy():
    return crew_card.failure_policy()


def _words(key, fallback):
    value = _policy().get(key)
    return tuple(str(w) for w in value) if isinstance(value, list) and value else fallback


def _wall_kinds():
    declared = _policy().get("wall_words")
    if not isinstance(declared, dict) or not declared:
        return _WALL_KINDS
    out = []
    for kind, words in declared.items():
        if kind == "thrash":
            out.append(("thrash", (crew_result.THRASH_REASON,)))
        elif isinstance(words, list) and words:
            out.append((str(kind), tuple(str(w) for w in words)))
    return tuple(out) or _WALL_KINDS


def _blocker_rx():
    return re.compile(r"(?<![a-z0-9])(?:%s)" % "|".join(_words("blocker_words", BLOCKER_WORDS)))


def heal_action(kind):
    """The deterministic action failure_policy names for a wall kind, or None (no mechanical remedy)."""
    declared = _policy().get("actions")
    if isinstance(declared, dict) and declared.get(kind):
        return str(declared[kind]).strip()
    return HEAL_ACTIONS.get(kind)


def wall_kind(text):
    """What walled a run, as one word from the policy's wall kinds ('other' when nothing matches).

    One owner for the words, so 'the same kind' can never be counted two ways.
    """
    low = (text or "").lower()
    for kind, words in _wall_kinds():
        if any(w in low for w in words):
            return kind
    return "other"


def failure_signature(run):
    """(status, wall kind) for a failed run; None when that run did not fail.

    The outcome alone is not a kind: two blocked runs for two different reasons must not count as
    one repeat (the owner's rule is 'the same kind', not 'any two failures').
    """
    status = str(run.get("status") or "").strip().lower()
    if status not in FAILED_RUN_STATUSES:
        return None
    text = " ".join(str(run.get(k) or "") for k in ("outcome", "error", "summary"))
    return (status, wall_kind(text))


def repeat_chain(card_id, runs=None, need=None):
    """The trailing runs that failed the SAME way, newest first - [] when there is no repeat.

    Read from the board (task_runs), never from the card's prose: the newest run first, stopping at
    the first run that did not fail or that failed differently.
    """
    if need is None:
        declared = _policy().get("escalation_repeats")
        need = int(declared) if isinstance(declared, int) and declared > 0 else ESCALATION_REPEATS
    rows = runs if runs is not None else q(
        "select id, status, outcome, error, summary, started_at, ended_at from task_runs "
        "where task_id = ? order by id desc limit 12", (card_id,))
    chain, sig = [], None
    for run in rows:
        sign = failure_signature(run)
        if sign is None:
            break
        if sig is None:
            sig = sign
        elif sign != sig:
            break
        chain.append(run)
        if len(chain) >= need:
            break
    # a chain shorter than `need` is not a repeat: one failure is not a pattern
    return chain if len(chain) >= need else []


def q(sql, args=()):
    conn = sqlite3.connect("file:%s?mode=ro" % KANBAN_DB, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def event(card, kind, payload):
    import crew_card
    return crew_card._append_card_event(card, kind, payload, db=KANBAN_DB)


def kanban_cli(*args):
    """The kernel's own command, so its events, promotion and notification all still happen."""
    import crew_card
    return subprocess.run([crew_card.hermes_bin(), "kanban"] + [str(a) for a in args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def release_block(card):
    """Lift a block without the CLI, for the run where the CLI call fails: the kernel's own `unblock_task`
    (promotion, parent re-gating, the `unblocked` event), called directly instead of through the command.
    Returns True when the card left `blocked`."""
    import crew_card
    kb, conn = crew_card.kb_conn(KANBAN_DB)
    try:
        return bool(kb.unblock_task(conn, card))
    finally:
        conn.close()


def heal_stamp(card, cls):
    """Have we already applied this class to this card in the same state? Then leave it alone."""
    rows = q("select payload from task_events where task_id = ? and kind = 'self_heal' "
             "order by created_at desc limit 5", (card,))
    return any((json.loads(r["payload"] or "{}").get("class") == cls) for r in rows)


def is_blocker(text):
    """A blocker starts at a word: 'rate' must not fire on 'moderate', 'auth' not on 'author' -
    a run error read as a blocker sends a healthy card down the dead-model heal."""
    return bool(_blocker_rx().search((text or "").lower()))


def is_auth_error(text):
    """A dead credential: the auth words name it (401, a rejected credential, no pool entry left)."""
    low = (text or "").lower()
    return any(w in low for w in _words("auth_words", AUTH_WORDS))


def is_dead_model_error(text):
    """A quota wall words: the provider is alive, only this model is spent."""
    low = (text or "").lower()
    return any(w in low for w in _words("dead_model_words", DEAD_MODEL_WORDS))


def card_proof(card):
    """The proof command heal may run for this card: the one it was opened with (crew_card's snapshot), never
    the body line - heal runs unattended, and the body is text a model wrote and anyone can edit."""
    import crew_card
    return crew_card.close_proof_command(card["id"])


def heal_dead_model(card, dry):
    import crew_card
    if dry:
        return {"class": "dead_model", "card": card["id"], "action": "would re-pin via the router",
                "fixed": True}
    out = crew_card.reroute_after_wall(card["id"])
    action = (out or {}).get("action") or ""
    event(card["id"], "self_heal", {"class": "dead_model", "outcome": str(out)[:200],
                                    "action": action, "ts": time.time()})
    if action == "rerouted":
        to = out.get("to") or {}
        return {"class": "dead_model", "card": card["id"],
                "action": "re-pinned on %s/%s" % (to.get("provider"), to.get("model")),
                "fixed": True}
    if action == "unpinned":
        return {"class": "dead_model", "card": card["id"],
                "action": "pin cleared: nothing on the agent floor is live, the profile's own model runs",
                "fixed": True}
    return {"class": "dead_model", "card": card["id"],
            "action": "no live pick fits (%s)" % action, "fixed": False}


def heal_stale_verify(card, dry):
    import crew_card
    cmd = card_proof(card)
    if not cmd:
        return None
    if crew_card.verifier_block(card["id"]):
        return None     # the verifier's judgement stands over a passing proof: the coordinator decides
    if dry:
        return {"class": "stale_verify", "card": card["id"], "action": "would re-run: %s" % cmd[:70],
                "fixed": False}
    res = crew_safety.run_proof(cmd, None, 240, crew_safety.proof_mode(card["id"], cmd),
                                 card=card["id"])
    if res.blocked:     # not a failed proof: the owner is asked (the coordinator reads `blocked`)
        return {"class": "stale_verify", "card": card["id"], "fixed": False, "blocked": res.blocked,
                "command": cmd, "action": "proof blocked by Hermes safety: %s" % res.blocked[:120]}
    rc, out = res.rc, res.out.strip()
    head = " ".join(out.split())[-600:]
    if rc != 0:
        event(card["id"], "self_heal", {"class": "stale_verify", "ran": cmd[:200], "rc": rc,
                                        "verdict": "still failing", "ts": time.time()})
        return {"class": "stale_verify", "card": card["id"], "action": "proof still fails (rc=%d)" % rc,
                "fixed": False}
    lifted = crew_card.lift_block(card["id"])       # the kernel's unblock, plus the block counter reset
    p = type("Lift", (), {"returncode": lifted["rc"]})
    fell_back = False
    if p.returncode != 0:
        # The card must leave the block even when the CLI cannot (a busy board during a parallel proof
        # run does this): the reward for the healed proof is the card leaving the block, not the call.
        fell_back = release_block(card["id"])
    event(card["id"], "self_heal", {"class": "stale_verify", "ran": cmd[:200], "rc": rc,
                                    "verdict": "proof passes now", "unblock_rc": p.returncode,
                                    "direct_release": fell_back,
                                    "output_head": head[:300], "ts": time.time()})
    return {"class": "stale_verify", "card": card["id"],
            "action": "proof exits 0 now, unblocked (rc=%d)" % p.returncode, "fixed": True}


def safely(fn, card, dry):
    """A remedy must survive one bad card: record the failure and carry on.

    fn takes exactly (card, dry) - the pair every heal helper above takes. A helper with a third
    parameter raises TypeError when this call binds it, before that helper's own guards run, so the
    card is never healed and the pass reports "could not heal" on every single run.
    """
    try:
        return fn(card, dry)
    except Exception as exc:  # noqa: BLE001
        cls = getattr(fn, "__name__", "heal").replace("heal_", "")
        if not dry:
            event(card.get("id"), "self_heal", {"class": cls, "error": str(exc)[:200],
                                                "ts": time.time()})
        return {"class": cls, "card": card.get("id"), "action": "could not heal: %s" % str(exc)[:80],
                "fixed": False}


def heal_block_wall(card, kind, error_text, dry):
    """Block a card for a wall kind whose remedy is a block (auth, and the repeated kinds below).

    `auth`: the provider's credential was rejected, so every model of that provider is dead - the
    block names the provider (from the card's pin or the assignee profile) and never carries the
    error body or anything key-shaped. `timeout`/`spawn_failed` block transiently with the
    signature plus what to change; `tool_error` blocks for the owner with the sanitized tool
    signature. One block and one comment, stamped by heal_stamp."""
    action = heal_action(kind) if kind != "auth" else "block_owner"
    if action not in ("block_transient", "block_owner"):
        return None
    import crew_card
    if kind == "auth":
        err = card.get("last_failure_error") or error_text or ""
        if not is_auth_error(err):
            return None
        _model, provider = crew_card.card_pin(card["id"])
        if not provider:
            provider = crew_card.profile_model(card.get("assignee"))[0] or ""
        label = "auth"
        reason = ("Needs you: provider credential rejected (%s): re-add the key, then /crew-resume %s"
                  % (provider or "unknown provider", card["id"]))
        block_kind = "needs_input"
        comment = ("crew heal: the provider credential for %s was rejected, so this card is blocked "
                   "for the owner instead of burning retries on a new model of the same provider. "
                   "Next step: re-add the key, then /crew-resume %s" % (provider or "unknown provider", card["id"]))
    elif kind == "timeout":
        label = "timeout"
        reason = ("repeated timeout (%s): raise the card's max runtime or split the card, then retry"
                  % crew_card.sanitize_text(error_text, 160))
        block_kind = "transient"
        comment = "crew heal: %s on %s; blocked transiently (no model call needed)." % (reason, card["id"])
    elif kind == "spawn_failed":
        label = "spawn_failed"
        reason = ("repeated spawn failure (%s): check the worker binary/profile setup on the box, then retry"
                  % crew_card.sanitize_text(error_text, 160))
        block_kind = "transient"
        comment = "crew heal: %s on %s; blocked transiently (no model call needed)." % (reason, card["id"])
    elif kind == "tool_error":
        label = "tool_error"
        reason = ("Needs you: repeated tool error (%s): inspect the failing tool call, then /crew-resume %s"
                  % (crew_card.sanitize_text(error_text, 160), card["id"]))
        block_kind = "needs_input"
        comment = ("crew heal: %s; the same tool error repeated, so this card is blocked for the owner. "
                   "Next step: inspect the failing tool call, then /crew-resume %s" % (reason, card["id"]))
    else:
        return None
    if action == "block_transient":
        block_kind = "transient"
    elif action == "block_owner" and kind != "auth":
        block_kind = "needs_input"
    if dry:
        return {"class": label, "card": card["id"], "action": "would block (%s): %s" % (block_kind, reason[:120]),
                "fixed": True}
    kb, conn = crew_card.kb_conn(KANBAN_DB)
    try:
        ok = bool(kb.block_task(conn, card["id"], reason=reason, kind=block_kind))
    finally:
        conn.close()
    commented = False
    if ok:
        try:
            kb, conn = crew_card.kb_conn(KANBAN_DB)
            try:
                kb.add_comment(conn, card["id"], "crew heal", comment)
                commented = True
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - the block landed; a missing comment must not undo it
            commented = False
    event(card["id"], "self_heal", {"class": label, "outcome": "blocked %s" % block_kind if ok else "block refused",
                                   "action": reason[:200], "commented": commented, "ts": time.time()})
    return {"class": label, "card": card["id"],
            "action": ("blocked (%s): %s" % (block_kind, reason[:160])) if ok else "could not block: %s" % reason[:80],
            "fixed": ok}


def heal_repeat(card, dry):
    """Repeated same-kind failures (timeout/tool_error/spawn_failed): the deterministic action."""
    try:
        chain = repeat_chain(card["id"])
    except Exception:   # noqa: BLE001 - a repeat read must never break the whole heal pass
        return None
    if not chain:
        return None
    sig = failure_signature(chain[0])
    if sig is None:
        return None
    kind = sig[1]
    if kind not in ("timeout", "tool_error", "spawn_failed"):
        return None
    if heal_stamp(card["id"], kind):
        return None
    text = " ".join(str(chain[0].get(k) or "") for k in ("outcome", "error", "summary"))
    return safely(lambda c, d: heal_block_wall(c, kind, text, d), card, dry)


def heal_card(card, dry=False):
    """The remedies for one card, in order; the first that applies is the answer for it.

    ready + a quota/rate wall in last_failure_error -> dead_model
    blocked + a proof command that now exits 0 -> stale_verify
    Returns the remedy's result dict, or None when no remedy applies to this card in this state.
    """
    status = card.get("status")
    import crew_card
    if crew_card.parked_by_owner(KANBAN_DB, card.get("id")):
        return None             # /crew-stop parked it: it stays down until the owner continues it
    if status == "ready":
        err = card.get("last_failure_error") or ""
        if is_auth_error(err):
            if heal_stamp(card["id"], "auth"):
                return None
            return safely(lambda c, d: heal_block_wall(c, "auth", err, d), card, dry)
        if is_blocker(err) and is_dead_model_error(err):
            if heal_stamp(card["id"], "dead_model"):
                return heal_repeat(card, dry)
            return safely(heal_dead_model, card, dry)
        return heal_repeat(card, dry)
    if status == "blocked" and card_proof(card):
        if heal_stamp(card["id"], "stale_verify"):
            return heal_repeat(card, dry)
        return safely(heal_stale_verify, card, dry)
    if status == "blocked":
        return heal_repeat(card, dry)
    return None
