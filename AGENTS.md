# Rules for agents in this repository

Every plugin here serves **Claude Code and Codex CLI** from one code base.

- A change is made for both tools in the same pull request: code, hooks, skill text, docs.
  Where a tool can't do something, the code says so where it branches and the skill tells
  that tool's sessions what to do instead.
- A change is tested for both: each plugin's tests cover the Claude Code path and the Codex
  path (session identity, wake, hooks), and all tests of every plugin pass before a merge:

      python3 plugins/tick/tests/test_tick.py
      python3 plugins/review-gate/tests/test_review_gate.py

- Hooks share one `hooks/hooks.json` per plugin where the two tools' hook inputs and outputs
  agree (`session_id`, `stop_hook_active`, `{"decision": "block", "reason": ...}`); a hook
  tells the tools apart from its input, never by guessing.
- Tests never touch the real `~/.claude` or `~/.codex`: they use temporary homes and fake
  binaries (`TICK_CODEX_BIN`).
- This repository is public: no project names, machine or host names, local paths, account
  details or e-mail addresses in code, tests, docs, commits or pull requests, and no
  attribution lines.
