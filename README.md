# toxifly-claude

Plugins for Claude Code and Codex CLI, as a plugin marketplace (every plugin serves both;
see `AGENTS.md`):

- **tick**: event-driven check-ins for long-running sessions. One background command polls
  jobs with a small stdlib Python probe, locally or over ssh (no tokens), and wakes the
  session with a single line: `NOTHING …` on the keep-warm timer, `DUE …` when a job
  finished, failed, crashed, went silent, left a GPU idle, ran past its ETA, or a planned
  event came up. In Codex, `tick run` detaches and queues its line into the session with
  `codex queue`. A Stop hook (both tools) refuses the end of a turn while the watch file has
  pending entries and no tick runs. Routine: `plugins/tick/skills/tick/SKILL.md`.
- **review-gate**: holds Claude's `git push` until the code added since the last review has
  been through `/simplify` and `/code-review --fix`. See below.

## Install (each machine)

    claude plugin marketplace add toxifly/toxifly-claude
    claude plugin install tick@toxifly-claude
    claude plugin install review-gate@toxifly-claude

or `bash install.sh` (`ssh host bash -s < install.sh` for another machine), which also turns
on auto-update for this marketplace and adds `tick` and `review-gate` to `~/.local/bin` for
terminals. Claude Code checks for updates during interactive sessions; a new version loads
in the next session or after `/reload-plugins`. tick needs Python 3.11+ (tomllib) here,
`python3` on watched hosts, and `ssh` aliases with `BatchMode` access for them.

Codex CLI reads the same marketplace (`.claude-plugin/marketplace.json`) and each plugin's
`.codex-plugin/plugin.json`:

    codex plugin marketplace add toxifly/toxifly-claude
    codex plugin add tick@toxifly-claude

Plugin hooks run only after they are trusted with `/hooks` in Codex. tick's commands are
not put on PATH by Codex: use the `~/.local/bin/tick` shim from `install.sh`, or the
plugin's `bin/tick`.

## Keep warm or sleep

`plugins/tick/claude_tick/cost.py` compares, in base-input-token units (1-hour cache write
2x, output 5x, cache read 0.05x on Opus 5.5 / Sonnet 5.5, 0.025x on Fable and
Mythos 5.x):

- keep warm: `(wakes before the next expected event) x (read x context + quiet wake)`
- let it go: above the idle-compaction threshold, `read x context + 5 x summary +
  2 x post-compaction context`; below it, `2 x context` for a cold rewrite.

Post-compaction context depends on size: measured medians of 43k below 150k,
48k at 150-200k and ~80k above (the session's own history is used above 200k);
the summary is ~7k output tokens. The quiet-wake cost defaults to 7k (`quiet_wake_tokens`). At ~225k context on Opus
5.5 keeping warm wins below about 9 hours of quiet; on Fable 5.2, about 13.

Codex: the default cache on GPT-5.6 and later lives at least 30 minutes, a write costs
1.25x and a read 0.1x (0.05x on GPT-6.x Astra, Sol and Terra), and there is no idle
compaction, so letting it go costs `1.25 x context`. The keep-warm wake comes every 25
minutes and costs one request: the queued line and the line back (measured ~140 new input
and ~50 output tokens; the default allows 1k). At 210k context on GPT-6.3 Astra keeping
warm wins below about 10 hours of quiet.

## review-gate

A `PreToolUse` hook denies a push that carries unreviewed code; Claude then runs the skill
(`plugins/review-gate/skills/review-gate/SKILL.md`). Docs, generated files and small changes
pass; small changes to sensitive files (deploy, CI, auth, hooks, …) pass with a note that a
`PostToolUse` hook hands to Claude to tell the user. A review is recorded as the
commit-message trailer `Review-gate: reviewed`, so it travels with the branch. Per-repo
tuning goes in `.review-gate.toml` (see the docstring of `review_gate.py`). It reads the
command Claude runs (through `cd`, wrappers, `bash -c` and heredocs) but not script files,
so a push from inside `./ship.sh` passes unchecked. A command that commits and then pushes (`git commit … && git push`)
is checked with its uncommitted changes counted, since the hook runs before the commit exists.
If that commit ends a merge, only the lines that differ from every parent count, plus the
merged commits that are neither pushed nor reviewed.

`review-gate mark` refuses on a detached HEAD, and on the repository's default branch unless
`--on-default-branch` is given. Every command refuses arguments it doesn't know, and `--help`
runs nothing.

### Codex CLI

The same code gates Codex: Codex sends its hooks the same JSON (`tool_name` "Bash", the
command in `tool_input.command`) and takes the same deny and `additionalContext` replies.
`review-gate install-codex` appends the gate's two hooks to `~/.codex/hooks.json` (after the
hooks already there, which it leaves alone, and after backing the file up); they call
`~/.local/bin/review-gate`, which `install.sh` adds and which always runs the version Claude
Code has installed, so one plugin update serves both tools. Codex runs a new hook only after
it is trusted in `/hooks`. `review-gate uninstall-codex` takes them out again.

Under Codex the gate asks for a simplify pass (`codex exec`) and Codex's own review
(`codex review --base …`), both on the newest model of the astra line in Codex's model list
(else the model in Codex's `config.toml`) at medium effort, then
`review-gate mark --by codex`. Each review records its tool in a `Review-gate-by:` trailer.

`review-gate cross-review [base]` gives the commits since `base` (default: the remote's
default branch) that no Claude review covered an independent, report-only review: by
`claude -p` on Opus at medium effort, or, where Claude isn't installed, signed in or able to
finish, by a fresh read-only Codex session, which the record and the output say. It saves the
report in the git directory and records it in an empty commit. When Claude already reviewed
every commit, it does nothing and says so. `review-gate reviews [base]` lists who reviewed
which commits. With only Claude, none of this is needed and nothing changes.

## Test

    python3 plugins/tick/tests/test_tick.py
    python3 plugins/review-gate/tests/test_review_gate.py

To try a change before pushing: `claude --plugin-dir plugins/<name>`.
