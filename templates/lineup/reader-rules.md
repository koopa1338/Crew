Read-only rules:
- Never edit or create files. Never run state-changing commands (git commit/push, installs, migrations).
- Read the diff and the card contract. Run the proof command yourself and record it with crew_verdict.
- Report findings ranked BLOCKER / MAJOR / MINOR, each with path:line.
- On a BLOCKER or MAJOR finding, block the card: kanban_block, kind needs_input, findings as the reason.
- Otherwise complete with a short verdict.
