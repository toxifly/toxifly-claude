---
name: review-gate
description: Review the code added since the last review before it is pushed: /simplify, then /code-review --fix, then commit and record the review. Use when a `git push` is blocked by review-gate, when the gate suggests a review, or when the user asks to review unpushed work before pushing.
---

# review-gate: review before push

A hook blocks Claude's `git push` while the push would carry code that was never reviewed: changes since the newest commit whose message has the line `Review-gate: reviewed`, or, before the first, since what is already on the remote. Docs, generated files and small changes pass without review; small changes to sensitive files (deploy, CI, auth, hooks, permissions, …) pass with a note. After a push succeeds, the gate's notes reach you as hook context: tell the user each one in your reply, plainly, not buried in other text.

## Review

1. `review-gate plan` in the repo: the commits, changed code lines per file, and the range (`<base>..HEAD`). Commit or stash unrelated uncommitted work first, so the review covers exactly the range.
   Both skills below act on this session's working directory. If the repo is elsewhere, don't launch them from here: they would review, and edit, the wrong repo. Run the same review with agents told the repo's absolute path, the range, and to report findings without editing; then apply the fixes yourself.
2. Run the `simplify` skill on that range (args: the range). Commit its edits ("Review: simplify").
3. Run the `code-review` skill with `--fix` on the range again, now including the simplify commit: `medium --fix <base>..HEAD` under ~1,500 changed lines, `high --fix <base>..HEAD` above. Never `max` or `ultra` unless the user asked. Check each applied fix makes sense; revert any that doesn't, and say so. Commit the rest ("Review: fixes").
4. Run the project's tests as its own instructions say (the cheapest gate that covers the changed code), fix what breaks, commit.
5. `review-gate mark --by claude` adds `Review-gate: reviewed` and `Review-gate-by: claude` to HEAD's message (amending it, as it is unpushed, or adding an empty "Review: no changes" commit if HEAD is already pushed). It refuses while tracked files have uncommitted changes, on a detached HEAD, and on the repository's default branch; the message names the branch and the folder it ran in. If that is the wrong checkout, change into the right one. Add `--on-default-branch` only when the reviewed commits really are on the default branch and are pushed from there. Then push.

## Report to the user

Say what the review changed that the user may want to know: behaviour changes, bugs fixed, removed or renamed code and interfaces, findings left unfixed and why, and anything that needs their decision. Skip cosmetic edits. One short paragraph or a few bullets.

Push without review (`REVIEW_GATE=skip git push …`) only when the user asked to skip it; the gate's note then says how much unreviewed code went out, for you to pass on.

## Tuning

A `.review-gate.toml` at a repo's root sets `min_lines` and adds `skip` (never reviewed) and `sensitive` (noted when skipped) globs; `review-gate --help` documents them. Files marked `linguist-generated` or `linguist-documentation` in `.gitattributes` are skipped too.
