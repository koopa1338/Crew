# crew - reference

**Purpose:** the crew system for the kanban board. You type the ask, the coordinator turns it into
a card contract ("Done when:", proof command, token budget, role) - or asks you what is missing and
opens nothing. Then exactly one writer per card, an independent verifier profile that runs the proof
itself. There is no
mode switch: `/crew <ask>` is always available and normal chat stays untouched otherwise.

## Fresh install (3 commands)

```sh
# 1. install into a profile (copies plugin, scripts, roles, enables the plugin,
#    sets config, writes the graph http unit, retires the old heal and observer crons)
python3 install.py --profile NAME

# 2. publish the live graph over the tailnet (adds an https mapping for this node's MagicDNS name)
python3 install.py --profile NAME --publish

# 3. verify it (run from any shell; prints a readiness report)
hermes -p NAME plugins doctor crew
```

The graph service listens on `http://127.0.0.1:8799/` (change with `--graph-port`); `--publish`
maps it to `https://<node>.<tailnet>.ts.net:8445/` (change with `--https-port`). Take the mapping
down again with `tailscale serve --https=8445 off`.

Run from anywhere inside this repo checkout. Running it twice is safe: every step is idempotent
and an existing plugin dir is backed up to `<profile>/backups/crew-<stamp>/` before it is replaced.

## What `--check` does

`python3 install.py --check --profile NAME` changes nothing. It compares the profile against this
package and prints exactly what would change (including the unit content), then exits 0 when
the install is complete and 1 when something is missing or a role profile's first-call prompt is over
`prompt_budget_tokens`; it also prints each role profile's skills size and measured first call. Safe to
run at any time.

## Flags

- `--profile NAME`  target profile (default: `HERMES_HOME`, then `~/.hermes`)
- `--check`         dry run; change nothing, exit 0/1
- `--no-service`    do not write/enable the `crew-graph-http.service` user unit
- `--no-cron`       do not register the nightly proofs cron or retire the old heal and observer crons
- `--nightly-proofs` register the 03:00 proofs cron and its shim in `<profile>/scripts/` (off by default)

> Native Windows has neither systemd nor user cron: install with `--no-service --no-cron`, run
> `scripts/crew_graph_serve.py` for the dashboard, and schedule proofs with Task Scheduler if you want
> them. See [WINDOWS.md](WINDOWS.md).

- `--proofs-deliver TARGET`  where the nightly proofs report a failure (default `local`)
- `--chat-kanban`   enable the kanban toolset on the profile's zulip and telegram platforms (off by default)
- `--telegram-menu` put the crew commands first in the Telegram command menu (off by default)
- `--spill-cap`     set `hooks.output_spill.max_chars` on the owner profile (off by default)
- `--graph-port N`  local port for the graph http service (default 8799)
- `--https-port N`  tailnet https port used by `--publish` (default 8445)
- `--publish`       publish the graph over the tailnet with `tailscale serve`; only one tailnet login is let in
- `--publish-user LOGIN`  that login (default: the tailnet's single human login, else `--publish` refuses)
- `--publish-tag TAGS`  tailnet device tags also let in, comma list (e.g. `tag:admin`); a tagged device has no login
- `--no-profiles`   do not create/update the role profiles from `templates/`
- `--profile-prefix P`  name prefix for the role profiles (default `crew-`, so `crew-worker`)
- `--lineup NAME|PATH`  build the writer roles from a lineup (see "Lineups" below); `default` is the shipped
                    crew. Omitted: the lineup recorded in `crew.lineup`, else default, so an update keeps it
- `--uninstall-lineup NAME`  the reverse of `--lineup NAME`: its role profiles and their role skills are removed
                    entirely and its build folder goes; if it was in force the crew is the default one again.
                    The lineup file stays. Refused while a card assigned to one of its roles is open

## Commands

Fourteen entries. `/crew` and `/crew-diagnose` are agent turns (the `crew` and `crew-diagnose` skills): a plugin
command's handler can only return text and cannot start a turn, so a pass that needs the model is a
skill. `/crew-status`, `/crew-boards`, `/crew-usage`, `/crew-graph`, `/crew-stop`, `/crew-resume`, `/crew-adopt`, `/crew-unstuck`, `/crew-safety`, `/crew-proof`,
`/crew-lineup`, `/crew-take` and `/crew-done` are plugin commands, deterministic and free of any model call: the option is in the command
name, so `/help` and the platform command menus list exactly these (the historical menu table keeps
`/crew-usage` as an explicitly registered extra).
Everything else the owner once typed is gone: the coordinator loop heals, retries and asks, and the install
and role checks are `python3 install.py --check [--profile NAME]` (`hermes plugins doctor crew` only validates
that the plugin loads and registers; it reports nothing about roles, crons or profile drift).

- `/crew <ask>`            coordinator intake: critical check, the questions in one `clarify` form (up
                           to five, recommended option first; prose only when no UI), no card opened
                           until every field is the owner's own. The turn opens a 30-minute intake
                           window on that session, so the owner's answer turn opens the card without
                           a second `/crew`; the window closes on the first card out of it. The card is
                           opened with the kernel's `kanban_create` tool (`--chat-kanban` turns the kanban
                           toolset on for the chat platforms); a pre_tool_call guard refuses it outside a
                           `/crew` turn or an incomplete contract, rebuilds the body (Coordinator, Origin,
                           budget floor, assignee, skill, route pin) and a post_tool_call hook records the
                           origin, the brief, the units and the route. The turn ends at the card id;
                           the coordinator loop owns the card and crew_notify reports its ending
- `/crew-status [--board SLUG | --all]`  the crew cards in flight (newest eight) on the resolved board (a pinned board,
                           `CREW_BOARD`, the board of this folder's Hermes project, else Hermes's current board), or on
                           `--board SLUG`, or on every live board with `--all` (the board slug is the group header); each as
                           Title / ID / status / assignee,
                           the coordinator's last decision, and `Needs you: <question>` when the card
                           is blocked on an `ask_owner` decision. A configured usage governor adds one leading
                           `usage: rolling ...` line; keyless installs keep the status text unchanged
- `/crew-usage`            read-only shared allowance: rolling, weekly and monthly percent, the overall
                           OK / WARN / HOLD level, its reason and earliest clearing reset. `crew_card.py usage`
                           is the same. It never parks, releases or edits a card
- `/crew-boards`           every live board: slug and display name, the Hermes project bound to it, the crew cards
                           by status next to the plain cards, and the line `this directory -> <board> (<source>)`
                           (source: pin, explicit, project, project-board, current). `crew_card.py boards [--json]`
- `/crew-resume [<card id>|all] [--board SLUG] [--dry-run]`  one-step resume across boards. No argument lists every
                           crew card that is down on any live board (plain cards never): board, id, title, status, why
                           (parked by `/crew-stop`, blocked, a coordinator question for you, in triage) and the exact
                           command to continue. A card id resumes that card on whichever board holds it, with the
                           `/crew-unstuck` semantics (triage -> out of triage; blocked or parked -> `hermes kanban
                           unblock`, never raw SQL). `all` resumes every card `/crew-stop` parked and only those: cards
                           waiting on a decision of yours (a question, triage) print as `needs you`, other blocks as
                           `not touched`. `--dry-run` only reports. `crew_card.py resume ...` is the same
- `/crew-adopt <card id | --board SLUG --all-plain [--status todo,blocked,ready]> [role=R] [artifact=X] [for=Y] [done-when=Z] [proof-cmd=C] [lands=P] [supersede] [apply] [yes]`
                           turn plain cards (free-text body, assignee coder/scout/reviewer) into crew cards IN PLACE.
                           Without `apply` it prints the plan and a body diff and changes nothing: GOAL (the title), Lands at
                           (the card's workspace, else its project's primary folder, else the board's default workdir), Role
                           (coder -> worker, else the default writer), budget, coordinator, verify mode, the original body
                           kept under `Intake notes`, and the gaps only the owner can fill (Artifact, For, Done when, proof
                           command). The proof command is only ever taken from `proof-cmd=`; without it the card goes through
                           and the verifier asks the owner. Refused: a running or claimed card, done or archived, an
                           already-crew body, a proof's probe card. `apply` (owner only: refused inside any card's run)
                           needs every gap but the proof command filled and does `hermes kanban edit --body`, `assign
                           crew-<role>`, the origin snapshot (units, route, proof command), drops the kernel notify
                           subscription, comments `adopted into crew` and lifts a blocked/triage hold. An in-place card
                           keeps its id, links and worktree but gets no role skill and no 60m runtime cap (the kernel has
                           no setter); `supersede` opens a new crew card on the same board instead and archives the old
                           one, each commented with the other's id. `--all-plain` plans every eligible plain card; its
                           `apply` also needs `yes`. A whole board: `--all-plain --emit-fields FILE` (plan
                           only) writes one JSON line per eligible card (`id title status assignee role lands` filled,
                           `artifact for done_when proof_cmd` empty); the owner fills them in and `--all-plain --fields-file
                           FILE --apply --yes` adopts the cards whose line is complete and reports the rest as `needs you`
                           (a file id that is no eligible card is reported too). The file is read as data, never run;
                           `proof_cmd` only comes from it or from `proof-cmd=`. A bulk apply refuses one shared
                           `artifact`/`done-when` across several cards. `crew_card.py adopt --card ID [--board B] [--role R --artifact X --for Y
                           --done-when Z --proof-cmd C] [--apply] [--supersede] [--json]` is the same
- `/crew-graph <card id|latest> [--watch N | --html [NAME]]`  one card's flow graph (layered box
                           nodes); `--watch N` renders two frames N seconds apart, `--html [NAME]` writes
                           the self-contained HTML (a bare file name, under the profile's `cache/scratch/`) plus its JSON and prints the absolute paths
- `/crew-stop [<card id>] [--archive] [--dry-run]`  PARK one card, or every open crew card, without destroying
                           work: kill each live run's worker process (never a pid whose command line it cannot
                           read), close the session it left open (Hermes's SessionDB), then hold the card with
                           the reason "stopped by owner (/crew-stop) - continue with /crew-unstuck <id>":
                           `hermes kanban block` (running/ready; Needs-you lane) or `hermes kanban schedule`
                           (parent-gated todo, already blocked). The coordinator, heal and notify leave a parked
                           card alone; the in-session watcher says "stopped by you" once. `--archive <id>` is the
                           explicit drop (`hermes kanban archive`); a bare `stop` only ever parks, never other
                           cards' work; `--dry-run` only reports. triage and review cards have no park verb in
                           the kernel and are reported NOT down. Open cards linked to the stopped one are named,
                           never followed silently
- `/crew-unstuck <card id>`  one card, on whichever board holds it (the alias of `/crew-resume <card id>`): a card the coordinator gave up on goes back in the queue: out of triage with
                           no change (the kernel's `specify_triage_task`), or `hermes kanban unblock` (also how a parked card continues, with its whole history)
- `/crew-take <card id> [--board SLUG] [--force]`  take any card yourself (owner-only: refused inside a
                           card's run, and an agent/tool call must never run it). Parks the card with the
                           `taken by owner` mark beside the `/crew-stop` mark, so `parked_by_owner` matches
                           it: no worker claims it and coordinator, heal, notify and the usage governor leave
                           it alone. `/crew-resume` lists it as `taken by you`; `resume all` does not release
                           it - only `/crew-resume <card>`, `hermes kanban unblock <card>` or `/crew-done` does.
                           Refuses done/archived and (without `--force`) running cards; `--force` stops the
                           worker with `crew_stop.stop_card` first. Prints only the human brief: id/title/
                           board, workspace path and branch, `git status --short` and the uncommitted diff
                           stat (never a reset or clean), then for a crew card the contract fields (Goal,
                           Artifact, Lands at, Constraints, Units, Done when, proof command) rendered from the
                           body, for a plain/adopted card the body verbatim, and the newest three comments
                           under `Amendments`. A `Worker notes:` trailer (rendered by `render_body` from
                           `worker_notes`) is worker-only and omitted; cards without it print in full. Records
                           one `taken by the owner (crew-take)` comment and a `crew_take` event; idempotent
                           when already taken. `crew_card.py take --card ID [--force]` is the same
- `/crew-done <card id> [--summary TEXT] [--override REASON] [--board SLUG]`  finish a card you took
                           (owner-only, same refusal). Refuses a card not taken by the owner unless
                           `--override` is given. Runs the card's own proof command - the owner-confirmed
                           snapshot via `close_proof_command`, never an argument - through
                           `crew_safety.run_proof` in the card's workspace and prints its real (sanitized)
                           output. PASS records the verdict where `crew_verdict` records it (`by=owner`; the
                           close rule counts it), completes the card (`--summary`, else head sha + diff stat)
                           and clears the take. FAIL (or no proof command) does not close: it names the failed
                           check and the exact `--override` form. `--override REASON` (at least 10 characters)
                           closes even on FAIL/none with `--force` semantics, records a `crew_done_override`
                           event and the visible comment `owner override: <reason>; proof was FAIL|none`.
                           The coordinator audit turns a `crew_done_override` completion into an `owner_close`
                           decision and never re-runs or reopens it. `crew_card.py done --card ID
                           [--summary T] [--override R]` is the same; `crew_card.py held` lists the held cards
                           (governor holds, `needs_owner` dead-key blocks, transient heal blocks, crashed/
                           gave_up/timed_out runs with a dirty worktree: id, title, why, workspace, exact
                           `/crew-take <id>`), and `/crew-status` ends with the same
                           `held - you could take these` section. Read-only
- `/crew-safety [brave|safe]`  no argument shows the proof safety mode; `brave` sets `approvals.mode: off`
                           in the crew role profiles, `safe` restores what each had before
- `/crew-proof <card id> <yes|brave>`  the owner's answer to a proof question: `yes` accepts the proof command
                           the coordinator proposed, `brave` runs a proof Hermes flagged as dangerous. It is the
                           only route that records consent - the snapshot trusts a `proof_confirm` event with
                           `by=owner`, and only this command writes one, so a card's own run can never answer
                           its own proof question (the old `proof-answer` CLI is gone)
- `/crew-lineup [use NAME | show NAME | add <https-url|path> | save NAME [--allow X] | default | uninstall NAME]`  no argument: the active lineup,
                           its status (`<crew>/lineup.json`) and the lineups available. `use` switches in the
                           background (the installer with `--lineup NAME`, log in `<crew>/lineup-install.log`),
                           no ask; `show` prints every role, model, toolset and text; `add` fetches a lineup and
                           its `_file` texts into `<crew>/lineups/.pending/` and shows them, saving nothing;
                           `save` moves it into place, naming any file it overwrites; `default` goes back to
                           worker + content; `uninstall NAME` shows what would go and, with `--yes`, runs the
                           installer's `--uninstall-lineup NAME` in the background (the lineup file stays).
                           `/crew --lineup NAME <ask>` (or `--lineup=NAME`) starts the same
                           switch and runs the intake at once
- `/crew-diagnose [state]`  the read-only pass (a skill, so it runs in this session's own turn): every
                           card sitting in that state (`blocked` when none is named) with its id, kind,
                           wait and reason, then how each would resume and who takes that step. It
                           diagnoses only - no retry, no unblock, no stop, no comment, no card

Why two names: a plugin slash command is always dispatched before skills and its handler can only
return text (it cannot start an agent turn), so the plugin registers `crew-<option>` and never
`crew`. The intake needs an agent turn, so it is a skill.

### Lessons

`scripts/crew_lessons.py` owns `<base home>/crew/lessons.md` (`- YYYY-MM-DD [roles] text`, roles = worker,
content, verifier, coordinator or all; max 400 characters a lesson, newest 50 / 8 KB kept, identical roles+text
stored once). Record: the `crew_lesson` tool (`role`, `text`). Read: the `pre_llm_call` hook
`crew_handoff_hook` adds a `<crew-lessons>` block (the role's and `all`) to each card session's first turn;
`crew_intake_preload` appends the `all` ones to `<crew-facts>`. The `pre_tool_call` guard refuses `skill_manage`
on any skill under the plugin's `skills/` in every profile. The lessons file itself is data, never shipped (the script is).

### Usage governor

`scripts/crew_usage.py` reads a provider meter through a small adapter, caches the
sanitized answer for about 60 seconds, and fails open on timeout, HTTP error, unreadable JSON or a missing key.
Three adapters ship (`crew.usage_adapter`, default `hermes`):

- `hermes`: provider independent. The account limits Hermes itself reads for the provider
  (`agent.account_usage.fetch_account_usage`: Anthropic subscription session and week windows, Codex, OpenRouter,
  any provider plugin's usage hook), with Hermes' own credentials. The provider is `crew.usage_provider`, else the
  coordinator profile's. A window labelled week is the weekly meter, the others the rolling one; model-family
  windows (Opus week) are ignored. A provider without a meter fails open.
- `anthropic`: Console API keys. The rolling meter is the key's `anthropic-ratelimit-*` headers from a one-token
  probe through the anthropic SDK (`crew.usage_probe_model`, default `claude-haiku-5-5`). An OAuth token or a 429
  without those headers is unreadable, never a HOLD. Weekly comes from the ledger when weekly caps are set.
- `ledger`: owner caps on what this install's sessions spent, summed from every profile's `state.db`
  (`crew.usage_rolling_tokens`, `usage_weekly_tokens`, `usage_rolling_usd`, `usage_weekly_usd`,
  `usage_rolling_hours` default 5, `usage_cache_read_weight` default 0.1). No cap set: inactive.

A third-party adapter registers in `crew_usage.ADAPTERS` with `read(config, key)` (or the legacy
`fetch(endpoint, key, timeout, opener, user_agent)`) and `needs_credential = False` when it reads no key.
Rolling and weekly levels use separate settings (`crew.usage_rolling_warn/hold`, `crew.usage_weekly_warn/hold`;
defaults 70 and 90); monthly is informational. A `rate-limited` meter is HOLD. On the dispatch tick, WARN holds
ready cards with priority <= 0 and HOLD holds every ready card; running cards are never touched. Holds use the
kernel block reason `usage-warn until <resetsAt>` or `usage-hold until <resetsAt>` plus a visible governor comment.
Release happens only while that governor reason is still the newest lifecycle event, so owner questions and
`/crew-stop` parks are never released by the governor. Endpoint, provider, credential row, cache/timeout and the
explicit User-Agent are settings (`crew.usage_*`, or a `usage_governor` mapping in roles.json); the credential
itself remains in Hermes' pool. Set `crew.usage_governor: off` to disable it and release governor-held cards.

The governor is pool-aware. `allowance_pool` in roles.json maps a provider's models to shared-allowance
pools (`{"<provider>": {"_default": "<paid pool>", "free": [models]}}`; the shipped file maps none). A card is parked only when its effective model (the card's own model pin, else its
assignee profile's default model) sits in a paid pool at WARN or HOLD; a card on the `free` pool is never
parked, and a card whose pool is unknown is parked only at HOLD. The same pools drive the quota reroute: a
paid usage wall never re-pins to another paid sibling of the spent pool, it re-pins to a free-pool model
when the role allows it, else the card blocks `transient` until the allowance resets. Providers without a
pool mapping keep the previous behaviour.

### Failure policy

The heal lanes are data in `roles.json` (`crew_card.failure_policy()`, with `crew.failure_policy.*` settings
replacing single keys: comma lists for word lists, an integer for the repeats, `...actions.<kind>` for one
action). `blocker_words` picks a held ready card up (`is_blocker`); `dead_model_words` (quota/rate/429/403)
still routes to `heal_dead_model`. `auth_words` (401, unauthorized, invalid credential, invalid api key, no
available entries) is the dead-key lane: `crew_heal.heal_block_wall` blocks the card `needs_input` with
"provider credential rejected (<provider>): re-add the key, then /crew-resume <card>", one sanitized comment,
and no error body or key-shaped string; `heal_stamp("auth")` makes a second pass a no-op. After
`escalation_repeats` (2) same-kind failures (`repeat_chain` over `wall_words`), `heal_repeat` applies
`failure_policy.actions`: `timeout` -> `block_transient` (the reason names the signature and says to raise the
card's max runtime or split it), `tool_error` -> `block_owner` with the sanitized tool signature,
`spawn_failed` -> `block_transient`. Owner-parked and running cards are never touched; an unknown action is
left to the coordinator. `fallback_blocklist` (role -> [{provider, model, why}]) drops a model from the
fallback chain `install.py` writes (and `--check` compares) and flags it in the lineup preview; an empty
blocklist changes nothing. `model_ceiling` (role or task class -> a `model_class` name from roles.json)
refuses a pin above the ceiling in `contract_gaps`/`finish_card` unless `--allow-expensive "<reason>"` is
passed, recorded as an `expensive_pin` card event; the shipped ceiling is empty. Rollback: edit/empty the data
(or set the `crew.failure_policy.*` overrides), or revert the feature commit. The usage governor meters one
provider (`usage_governor.provider`): a ready card whose effective provider (its pin, else its assignee
profile's) is another one is never parked by it.

### Plans: ordered children and the mechanical close-out

`crew_plan` and a coordinator `split` open a parent contract card, the children and a close-out card. Children run
in parallel by default. A child's optional `after: [1, ...]` names earlier siblings (1-based) it waits for: the
kernel links them as its parents, so it becomes ready only once they are done, and its body gets a `Builds on:`
line telling the writer to read their completion summaries first. A forward, self or out-of-range reference is
refused. This is how a feature runs scout -> coder -> reviewer.

A close-out whose proof is a plain command carries `Close-out: mechanical` and is opened blocked (a sticky initial
block: the dispatcher never spawns a session for it). The coordinator loop closes it itself: on a child's
`completed` event, or an event of the close-out, once every child is done it runs the proof through its own verdict
path; PASS completes the card (`close`, `mechanical: true`), FAIL comments the output tail and asks the owner once.
Every outcome is a `crew_decision` for the triggering event id. A `.crew/` script proof (`Verify: independent`)
keeps the verifier session.

### Retry hand-off and verdict output

A verdict line keeps `output_head` (4000 chars) and, for longer output, `output_tail` (the last 2000): test
runners print the failure summary last. The retry hand-off (`crew_handoff.py`) carries the end of the last
failing proof run when the newest verdict is a FAIL, and the coordinator's decision facts show the end of a FAIL.

## Boards

The board a crew command acts on is the first of: a pinned `HERMES_KANBAN_DB` / `KANBAN_DB`; an explicit
`--board SLUG` (or `CREW_BOARD`); inside a dispatched run (`HERMES_KANBAN_TASK`), the dispatcher's board; the board
of the Hermes project bound to the working folder (project board, else its `board_slug`); Hermes's current board.
A command that names a card finds it on whichever live board holds it (`crew_card.find_card_board`); that covers
`/crew-stop`, `/crew-graph`, `/crew-diagnose` (and the `crew_diagnose` tool, which also takes an optional `board`),
`/crew-resume` and `/crew-unstuck`. The park-everything form of `/crew-stop` takes `--board SLUG` (one board) or
`--all` (every live board); archived boards are skipped and cards without the crew contract are never touched.
`/crew-boards`, `/crew-resume` and `/crew-adopt` are described under Commands above.

Install this fork instead of the upstream plugin: `hermes plugins install koopa1338/Crew` (origin is
https://github.com/koopa1338/Crew).

## Flow graph
- The step lines under a card are a six-line terminal window: a new line slides in at the bottom, the oldest slides out, and a tool call in flight ticks a stopwatch on its chip
- An edge into a node that is working carries a dot travelling along the path, over a dashed flow line; it settles to a plain line when the node finishes

`/crew graph` projects one card into a live flow graph modelled on zoetrope: one node per card,
worker run, worker session and subagent session, edges parent -> child, node status read from
colour alone (green alive, gold done, red failed), Sugiyama layered layout, steps in timestamp
order. It reads the shared kanban board (`kanban.db`) and the per-profile session store
(`state.db`, `sessions` + `messages`), both read-only; the worker session is the card's
`tasks.session_id` when set, else matched by run time window. Run the script directly for the
extra modes: `python3 scripts/crew_graph.py --card ID [--watch N|--json PATH|--html PATH]`
(`--html` writes one file: the dashboard app inlined plus a snapshot of the card, no server needed, no polling).
Always-on: `crew_graph_serve.py` (unit `crew-graph-http.service`) serves one thin page at `/` and `/card/<id>`
(it loads `/app.js`, the React app in `scripts/crew_dashboard/app.js`), the data at `/board.json`,
`/card/<id>.json` and `/healthz`, rebuilt per request. A card id that names no card answers 404.

### Card JSON fields the Desktop UI reads

- `situation.proof_ask`: the kind of proof question waiting for the owner (`"blocked"`: Hermes flagged the proof
  command; `"rescope"`: the coordinator proposed a new one), `""` when none. It switches the **Proof** button on
  (`crew_graph.proof_ask_kind`, from `crew_card.pending_proof_ask`).
- `nodes[].text[]`, the transcript of a run or session node: `{ts, text, raw?}`. `text` is the message on one line
  (whitespace folded), which the browser's `.msg p` draws. `raw` is the same words with their newlines (trailing
  blanks trimmed, blank-line runs folded to one), present only when it differs from `text`; Hermes Desktop hands
  it to the chat's markdown renderer so lists and code fences stay lists and code fences
  (`crew_graph._say_raw`).

### Action route (Desktop's button bar)

`POST /api/plugins/crew/action/{unstuck|retry|proof|stop}`, served in-process by `dashboard/plugin_api.py`. The same
commands as `/crew-unstuck`, `/crew-proof`, `/crew-stop` and the retry of `crew_card.py`, so a button and a slash
command do the same thing.

| Field | Meaning |
|---|---|
| `card` (required) | the card id, `t_` plus hex; anything else answers 400 `Invalid card ID format` |
| `mode` (`proof` only) | `yes` (default) accepts the proposed command, `brave` runs a flagged one; any other value is 400 |
| `confirm` (`stop` only) | must be `true`: a stop kills the run and parks the card, so a call without it is 400 and nothing happens |

The name is checked against the four-name allowlist again on the server (unknown name: 400 `unknown action`). The
answer is `{"ok": bool, "text": str}`; a command that raises answers `ok: false` with the reason, never a hang. The
UI offers a button only when the card's state allows it (`ui/src/components/ActionBar.tsx`: Unstuck on a triage,
blocked or parked card, Retry on a done, blocked, failed or triage one, Proof when `situation.proof_ask` is set, Stop while a
run is live) and asks the app's confirm dialog before Stop.

## Roles in the graph

Every node carries the role doing the work. The card node is the coordinator; run, session and
subagent nodes carry the card's writer role, read from the `Role:` line of the card contract
(the intake's `Role:` row is worker or content). Each run of the `crew_verdict` tool (or `crew_card.py verdict` from the CLI)
appends a verdict line (`by`, `run_id`, PASS only on rc 0) to `$HERMES_HOME/crew/verdicts/<card>.jsonl`,
the only verdict record; the verifier node and its chip read the newest line since the card's newest claim.
`kanban_complete` on a crew card is refused, in every profile, unless the card's proof command has a PASS
line there and no check failed after it (`crew_card.close_check`). "The card's proof command" is the one
snapshotted in the card's `origin` event when it opened (or the one an applied coordinator `rescope` set), so
a rewritten `proof command:` line can never produce a PASS. The `Verify:` contract line picks who runs it:
`proof` (default when a proof command is named: the writer calls `crew_verdict` and closes the card, no
verifier session, `kanban_request_review` is refused) or `independent` (the writer requests review, the card's
model pin is swapped for the router's `review` pick, the verifier runs the proof plus one extra check and
closes it). A proof command that runs a script in a `.crew/` folder (`python3 <landing folder>/.crew/<date-time-slug>/verify.py`, one folder per card) is
always `independent` (a `proof` card is coerced, `crew_card.coerce_verify`): the VERIFIER writes that script from the
card's `Done when` (and `Inputs`), never the writer (the plugin's role guard refuses a worker or content write, patch or
terminal write under `.crew/`; the verifier's file tools reach `.crew/` only). The script is bound by hash at its first
run; it changes only through a coordinator `revise_script` decision: without `delegate` the script is accepted as it is
(reason recorded), with `delegate` the card goes to the verifier's review step (`crew_card.send_to_verifier`) to rewrite
it, and the new hash is recorded with `by=verifier`, the reason and `authorized_by=<decision id>`. A command-only proof
stays `Verify: proof`. The optional `Inputs:` contract line (paths, URLs, or short quoted text, at most about 2000
characters) is read by the writer before it starts and checked by the verifier and the coordinator next to `Done when`.
Either way the coordinator loop re-runs the proof once after the card is done (`by=coordinator`,
an `audit` decision); a FAIL comments on the done card and opens one follow-up card under it. The owner's override is
`hermes kanban complete --force` from the CLI, which the coordinator loop records as an `owner_close`
decision. Two failed verifications go back to the writer (`request-changes`) or block the card as
`transient`; the coordinator decides, the owner is not asked. The page draws a
role roster on the left (click to focus), role badges and borders on cards, tool-call chips
(`write_file x3`, yellow pending, green ok, red failed), green edges into running nodes, wheel
zoom with a status-block view when zoomed out, a minimap, and `f` fit, `0` reset, `F` follow.

## Role profiles

`install.py` creates one profile per role from `templates/profiles/<role>/` (see
`templates/README.md`): `crew-coordinator`, `crew-worker`, `crew-content`, `crew-verifier`. Each gets the persona (`SOUL.md`), the model for the role, the toolsets the role
has (`platform_toolsets.cli`: a kanban worker is a `chat` run, so this list is exactly its tools) and
must not have, its own copy of the plugin, scripts and roles file, and the plugin enabled.
A file you edit in a profile is never overwritten: the installer records the hash of what it
shipped and only replaces a file still equal to that record. Your own template values go in
`<Hermes home>/crew/templates/<role>/` (`settings.conf` keys override the shipped ones one by one, a
`SOUL.md` there replaces the shipped persona), which an update never touches; `CREW_TEMPLATE_OVERRIDES`
names another folder. Only owner keys are taken (`model.*`, `fallback_providers`, `agent.max_turns`,
`skills_extra`); a gate key or a key written twice is skipped and reported (see `templates/README.md`).

A role profile is slim. `hermes profile create --clone-from` copies the installing profile's whole
skills tree (47 MB here); the installer then cuts `<profile>/skills/` down to `skills/crew/` (the role
skills this package ships) plus what the role's `settings.conf` names in `skills_extra = [category/skill]`
(paths under the installing profile's skills dir), and writes `.no-bundled-skills` so `hermes update`
does not re-seed the rest. A role with no `skills` toolset gets no skills index in its system prompt
either (`agent/system_prompt.py` adds it only when a skills tool exists). `install.py --check` prints,
per role profile, the skills size and the first-call prompt measured from the newest kanban sessions in
that profile's `state.db` (the smallest per-call average of input + cache read + cache write, an upper
bound on the first call), and fails when it is above `prompt_budget_tokens` in `roles/roles.json`.
The installing profile's own skills are never touched.

`crew.role` is what activates the guards: a per-card token budget hard stop, an iteration cap per run
(`agent.max_turns` in the role's settings: 60 writers, 30 verifier), a thrash stop (after
`max_consecutive_failures` in roles.json failed tool calls in a row, or `max_window_failures` of the last
`failure_window_calls` (8 of 25: the failures scattered between ok results that a streak never sees), every
tool but the `kanban_*` ones a blocked card may use is refused and the run ends with a `transient` block for
the coordinator), and for
`crew-verifier` no write / patch / send / delegate / code-execute tools plus a terminal that
refuses commands which write, move, delete, commit or send. `crew_card.py open` assigns the card to
the role's profile (`crew-worker`, `crew-content`) and falls back to the installing profile when
that profile is absent.

### Lineups

A lineup (`crew-home/lineups/README.md`) is a JSON file of 1 to 12 writer roles that replace `worker` and `content`;
`coordinator` and `verifier` are always there. User lineups live in `<crew>/lineups/<name>.json` (`<crew>` is
`<base Hermes home>/crew/`). The package ships `security`, `design` and `pentest` in `crew-home/lineups/`, a
mirror of `<crew>/`: the installer copies them into `<crew>/lineups/` (step `lineups`), never over a copy the
owner edited, and updates an unedited copy when the package changes. A name is looked up in `<crew>/lineups/`
first, then in the package's `crew-home/lineups/` (so `--lineup NAME` works before the first install).
`scripts/crew_lineup.py` validates a lineup and builds it into `<crew>/lineup-build/<name>/`: a `roles/roles.json`
with the core roles plus the lineup's writers, their briefs, `templates/profiles/<role>/` (SOUL.md and a
settings.conf derived from the worker's) and `skills/crew-role-<role>/SKILL.md`; roles with no text of their own
get it from `templates/lineup/`. The installer then takes roles, role templates and role skills from that
overlay, records `crew.lineup` in the installing profile's config and the state in `<crew>/lineup.json`
(`active`, `status` building / ready / failed, `error`, `roles`, `updated`, `source`). Owner overrides in
`<Hermes home>/crew/templates/<role>/` still apply. A role profile crew created for a role the new lineup
drops is removed, unless it has open cards: then it is kept and reported. `--check` only reports.

    python3 scripts/crew_lineup.py list | show NAME | validate NAME | build NAME | state

## Layout

```
plugin.yaml            manifest v2 (five hooks: pre_tool_call, post_tool_call, pre_llm_call,
                       post_api_request, api_request_error)
__init__.py            the plugin: one command per plugin option (/crew-status, /crew-graph, /crew-stop),
                       role guards (budget, verifier read-only)
templates/profiles/    one editable directory per role: SOUL.md + settings.conf
templates/lineup/      SOUL.md, brief.md, skill.md: the generic texts for a lineup role without its own;
                       writer-rules.md: crew's mandatory writer rules, always part of a lineup role's skill
crew-home/lineups/     shipped lineups (security, design, pentest) the installer copies into <crew>/lineups/, and the format
roles/roles.json       the roles: coordinator, worker, content, verifier
roles/briefs/*.md      one short contract brief per role
skills/crew/           the intake skill behind /crew
skills/crew-verifier/  verification checklist skill
skills/crew-role-worker/ + crew-role-content/  what a writer card is forced to load
scripts/crew_tools.py  the `crew` toolset the roles call (crew_plan and crew_proof_check are in `crew_intake`, owner and coordinator only): crew_verdict, crew_progress, crew_proof_check, crew_lesson, crew_plan, crew_diagnose
scripts/crew_lineup.py  lineups: find, validate, preview, fetch/save, build the overlay, the lineup.json state
scripts/crew_card.py   open a card from a contract, plan a parent with child cards, run a verdict
scripts/crew_coordinator.py    the coordinator loop: one pass per dispatch tick over the board's events (heal, decide, ask the owner)
scripts/crew_heal.py           the mechanical remedies the loop calls first (a library; no command of its own)
scripts/crew_notify.py         the owner's return path: done / needs-you / abandoned, once each, via `hermes send` (run by the coordinator pass)
scripts/crew_lessons.py        the lessons file: record (the `crew_lesson` tool), per-role injection blocks
scripts/crew_watch.py          the in-session watcher (`crew_card.py watch --card <id>`): the intake runs it as a background terminal so a CLI session is told the ending; records it in notify-state so crew_notify stays silent
scripts/crew_graph.py          live flow graph (terminal + --watch + self-contained HTML)
scripts/crew_graph_serve.py    always-on HTTP surface for the graph (the shell at / and /card/<id>, /app.js, /board.json, /card/<id>.json, /healthz)
scripts/crew_dashboard/app.js  the dashboard app (board, card page, flow graph) for the browser; GENERATED from ui/src/browser.tsx
scripts/crew_dashboard/avatars/ + mark.svg + favicon.svg   the role faces, the header mark and the tab icon the server serves
desktop/plugin.js      the Hermes Desktop page, GENERATED from ui/src/desktop.tsx (same components as app.js)
dashboard/             the Hermes web dashboard tab: manifest.json, dist/index.js (fetches app.js with the SDK's authedFetch and runs it), plugin_api.py (the JSON routes, /app.js, `POST /action/<name>`, the JSON avatar at `/embed/avatar/*`)
ui/                    source of both generated files (TSX), `node ui/build.mjs` builds, `--check` proves they are current
scripts/crew_option_commands_proof.py  proof that every option is its own command in the live registry
scripts/crew_proofs.py         runs every proof, each on the crew-proofs board (see "Proofs" below)
scripts/crew_proof_board.py    the proofs board: its env, the exit-2 guard, scratch boards, a dashboard for a proof
install.py             the installer
install.sh             thin wrapper
```

## Proofs

Every proof seeds its cards on the kernel's own `crew-proofs` board (`~/.hermes/kanban/boards/crew-proofs/`), never
on the live one. `install.py` creates it (`hermes kanban boards create crew-proofs`, step `proofs-board`);
`crew_proofs.py` creates it too if it is missing and runs each proof with the env that pins it
(`crew_proof_board.proofs_env`: `HERMES_KANBAN_BOARD`, `HERMES_KANBAN_DB`, `KANBAN_DB`, workspaces and attachments
roots). A proof that seeds cards calls `crew_proof_board.proof_db()` first: a pin on the live default board, no pin at
all, or a pinned file that does not exist exits 2 before anything is created. Run one by hand with
`crew_proofs.py --only <word>`. A proof that reads the dashboard over HTTP starts its own server on the proofs board
(`crew_proof_board.graph_base()`), and its cleared-notification file lives beside the board, not in the owner's home.

One held-back proof is a live-service proof on purpose, because its subject is the live gateway
(`LIVE_BOARD` in `crew_proofs.py`: `crew_graph_flow_check`). It runs only with `--card` and unpinned and seeds PROBE
cards on the live board. `crew_notify_proof` runs on a scratch board (`--send TARGET` adds one real `hermes send`). The kernel-only leg (a card opened from a topic
records that topic as its origin) runs on a scratch board in `crew_origin_open_proof.py`, and the walks of one
`Verify: proof` and one `independent` card to done are `crew_two_stage_proof.py`.

**PROBE filters stay for now.** The spec removes them after one clean nightly run; that run has not happened, and the
live-board proofs above that seed cards still seed PROBE cards on the live board. Remove these, in one commit, once a nightly run
left no `PROBE%` title on the default board (`select count(*) from tasks where title like 'PROBE%'` is 0) and the
proofs have a sender/gateway of their own on the proofs board:

- `scripts/crew_graph_serve.py`: `PROBE_RX` and `is_probe_card` (lines ~54-61), the `"test"` tile key (~137), the
  `test_cards` filter and its `?all=1` reveal (~145-149), the attention-list filter (~295-299).
- `scripts/crew_card.py`: `PROBE_OWNER`, `probe_card`, and its use in the card list filter (~201-227);
  `scripts/crew_coordinator.py` (~704, the `ctx.probe` skip).
- `__init__.py`: `PROBE_TITLE_RX` and its two uses in `_open_guard` and `crew_open_hook` (~861, 915, 1362).

## Uninstall

```sh
hermes -p NAME plugins disable crew
rm -rf ~/.hermes/profiles/NAME/plugins/crew ~/.hermes/profiles/NAME/roles/crew
systemctl --user disable --now crew-graph-http.service
rm -f ~/.config/systemd/user/crew-graph-http.service
```

(or `hermes -p NAME config unset crew.roles_path crew.source_dir crew.lineup` to drop the recorded keys; for the default
profile use `~/.hermes/` in place of `~/.hermes/profiles/NAME/`).

## Repo conventions

- Private repository, `main` as default branch; topics per `TOPICS.md`.
- Commits: `type: summary` (`feat` / `fix` / `chore` / `docs`).
- No secrets (the pre-push hook scans for them), no binaries. Credentials by Bitwarden item name only.
